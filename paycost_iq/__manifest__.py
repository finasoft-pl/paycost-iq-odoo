{
    "name": "PayCost IQ",
    "version": "19.0.1.0.0",
    "summary": "Free overview of your online payments by method, provider, basket size and month. "
    "Optional one-time paid audit of your payment provider fees with ready-made negotiation messages.",
    "description": """
See how your shop gets paid: payment methods, providers, basket sizes and monthly volume, calculated inside
Odoo from your confirmed payment transactions. Nothing is sent anywhere for this overview.

Optionally, upload the fee report from your payment provider (Stripe, PayPal, Mollie, Adyen, Mercado Pago,
Razorpay, Xendit, iyzico, Przelewy24, PayU, Tpay) and order the full audit from the PayCost IQ service: your real rate by method and basket, the
same payments repriced at other providers' public price lists, the rate that is realistic at your volume, two
ready-made negotiation messages, and a free re-check after you negotiate. One-time payment, no subscription.
""",
    "author": "Finasoft",
    "website": "https://finasoft.pl/",
    "support": "kontakt@finasoft.pl",
    "category": "Accounting/Payment Providers",
    "license": "LGPL-3",
    "depends": ["payment"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/ir.model.access.csv",
        "views/pca_audit_views.xml",
        "views/menus.xml",
    ],
    "images": ["static/description/main_screenshot.png"],
    "installable": True,
    "application": True,
}
