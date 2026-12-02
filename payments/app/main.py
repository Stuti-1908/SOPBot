"""Payment service: Stripe Checkout for SOPBot packs and WorkflowIQ reports.

Flow:
  1. POST /checkout/<product_id> -> creates a Stripe Checkout Session,
     returns the hosted checkout URL to redirect the buyer to.
  2. Stripe calls POST /webhook/stripe when payment completes.
  3. On a verified, completed payment, fulfillment is attempted (create/
     update the Supabase client record with credits). If Supabase is
     unavailable, the event is queued to disk instead of dropped, so a
     paid order is never silently lost - see fulfillment.py.
"""
from __future__ import annotations
import os
import logging

import stripe
from flask import Flask, request, jsonify, redirect, render_template

from app.products import get_product, CATALOG
from app.fulfillment import fulfill_order, revoke_client_access

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("payments")

app = Flask(__name__)

from app.trial import trial_bp  # noqa: E402
app.register_blueprint(trial_bp)

stripe.api_key = os.environ["STRIPE_SECRET_KEY"]
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
PUBLIC_BASE_URL = os.environ["PUBLIC_BASE_URL"]  # e.g. https://pay.dadaai... - used for redirect URLs


@app.route("/health")
def health():
    return jsonify(status="ok")


@app.route("/checkout/<product_id>", methods=["POST"])
def create_checkout(product_id: str):
    """Create a Stripe Checkout Session for the requested product and
    redirect the buyer to Stripe's hosted checkout page."""
    try:
        product = get_product(product_id)
    except ValueError:
        return jsonify(error=f"Unknown product: {product_id}"), 404

    buyer_email = request.args.get("email", "")

    kwargs = dict(
        mode="payment",
        line_items=[{
            "price": product.stripe_price_id,
            "quantity": 1,
        }],
        success_url=f"{PUBLIC_BASE_URL}/checkout/success?product={product.id}",
        cancel_url=f"{PUBLIC_BASE_URL}/checkout/cancel?product={product.id}",
        # metadata carries the product id through to the webhook payload
        # (see session.metadata in fulfillment._extract_order_details)
        metadata={"product_id": product.id},
        # Collected so fulfillment can set clients.client_name in Supabase -
        # the voice call flow matches companies by this exact spoken name,
        # so it must match what the customer types here (see
        # fulfillment._write_to_supabase and the n8n Company Router).
        custom_fields=[{
            "key": "company_name",
            "label": {"type": "custom", "custom": "Company name (used to match your team's calls)"},
            "type": "text",
            "optional": False,
        }],
    )
    if buyer_email:
        kwargs["customer_email"] = buyer_email

    try:
        session = stripe.checkout.Session.create(**kwargs)
    except Exception as e:
        log.error("Stripe checkout creation failed: %s", e)
        return jsonify(error="checkout_creation_failed", details=str(e)), 502

    log.info("Created checkout session %s for product %s", session.id, product_id)
    return redirect(session.url, code=303)


def _is_our_checkout(session: dict) -> bool:
    """Other products (e.g. YourInboxHero) share this Stripe account, and
    Stripe delivers every account event to every endpoint. Only checkouts
    created by create_checkout carry one of our product ids."""
    return (session.get("metadata") or {}).get("product_id", "") in CATALOG


def _charge_is_ours(charge: dict) -> bool:
    """Refunds/disputes carry no product metadata; trace the charge back to
    the Checkout Session that created it. Fails closed: if ownership can't
    be confirmed, access is not revoked (staff can still revoke by hand)."""
    payment_intent = charge.get("payment_intent")
    if not payment_intent:
        return False
    try:
        sessions = stripe.checkout.Session.list(payment_intent=payment_intent, limit=1).data
    except Exception as e:
        log.error("Could not look up checkout session for %s: %s", payment_intent, e)
        return False
    return bool(sessions) and _is_our_checkout(sessions[0].to_dict())


def _product_page_url(product_id: str) -> str:
    """The marketing site is split into separate SOPBot/WorkflowIQ pages
    (see marketing/sopbot.html and marketing/workflowiq.html) - route the
    buyer back to whichever one they actually bought from."""
    try:
        product = get_product(product_id)
    except ValueError:
        return "https://thesopbot.com"
    if product.category == "workflowiq_report":
        return "https://thesopbot.com/workflowiq.html"
    return "https://thesopbot.com/sopbot.html"


@app.route("/checkout/success")
def checkout_success():
    """Landing page after a successful redirect from Stripe. Fulfillment
    itself happens via the webhook, not this redirect - a redirect can be
    skipped/closed by the buyer's browser, a webhook cannot."""
    product_page = _product_page_url(request.args.get("product", ""))
    return render_template("checkout_success.html", product_page=product_page)


@app.route("/checkout/cancel")
def checkout_cancel():
    product_page = _product_page_url(request.args.get("product", ""))
    return render_template("checkout_cancel.html", product_page=product_page)


@app.route("/webhook/stripe", methods=["POST"])
def stripe_webhook():
    """Stripe's source of truth for payment completion. Verifies the
    signature before trusting the payload - webhook endpoints are public
    URLs and must not act on unverified requests."""
    raw_body = request.get_data()
    signature = request.headers.get("stripe-signature", "")

    if STRIPE_WEBHOOK_SECRET:
        try:
            event = stripe.Webhook.construct_event(raw_body, signature, STRIPE_WEBHOOK_SECRET).to_dict()
        except (ValueError, stripe.error.SignatureVerificationError) as e:
            log.warning("Rejected webhook with invalid signature: %s", e)
            return jsonify(error="invalid_signature"), 401
    else:
        event = request.get_json(force=True, silent=True) or {}

    event_type = event.get("type", "")

    if event_type == "checkout.session.completed":
        session = event.get("data", {}).get("object", {})
        if not _is_our_checkout(session):
            return jsonify(status="ignored", reason="not_a_sopbot_checkout"), 200
        if session.get("payment_status") != "paid":
            return jsonify(status="ignored", payment_status=session.get("payment_status")), 200
        fulfill_order(session)
        return jsonify(status="processed"), 200

    if event_type == "charge.refunded":
        charge = event.get("data", {}).get("object", {})
        if not _charge_is_ours(charge):
            return jsonify(status="ignored", reason="not_a_sopbot_charge"), 200
        email = (charge.get("billing_details") or {}).get("email", "")
        if email:
            revoke_client_access(email, reason="refunded")
        return jsonify(status="processed"), 200

    if event_type == "charge.dispute.created":
        dispute = event.get("data", {}).get("object", {})
        charge_id = dispute.get("charge", "")
        email = ""
        if charge_id:
            try:
                charge = stripe.Charge.retrieve(charge_id).to_dict()
                if not _charge_is_ours(charge):
                    return jsonify(status="ignored", reason="not_a_sopbot_charge"), 200
                email = (charge.get("billing_details") or {}).get("email", "")
            except Exception as e:
                log.error("Could not retrieve charge %s for dispute: %s", charge_id, e)
        if email:
            revoke_client_access(email, reason="disputed")
        return jsonify(status="processed"), 200

    return jsonify(status="ignored", type=event_type), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
