import os
import hmac
import hashlib
import razorpay
from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-to-a-long-random-secret-key")

db_url = os.environ.get("DATABASE_URL", "sqlite:///orviqon.db").strip()
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "OrviqonAdmin@2026").strip()

client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

PLANS = {
    "starter": {"name": "Starter Plan", "price": 7999},
    "basic": {"name": "Basic Plan", "price": 14999},
    "standard": {"name": "Standard Plan", "price": 29999},
    "professional": {"name": "Professional Plan", "price": 59999},
}

class Partner(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    ref_code = db.Column(db.String(20), unique=True, nullable=False)
    upi_id = db.Column(db.String(100), nullable=False)
    commission_rate = db.Column(db.Float, default=0.20)

class Deal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    client_name = db.Column(db.String(100), nullable=False)
    client_phone = db.Column(db.String(20), nullable=False)
    client_email = db.Column(db.String(120), nullable=False)
    plan_name = db.Column(db.String(50), nullable=False)
    amount_paid = db.Column(db.Integer, nullable=False)
    ref_code = db.Column(db.String(20), nullable=False)
    commission_amount = db.Column(db.Float, nullable=False)
    razorpay_order_id = db.Column(db.String(100), unique=True, nullable=False)
    razorpay_payment_id = db.Column(db.String(100), unique=True, nullable=False)
    payout_status = db.Column(db.String(20), default="Pending")

with app.app_context():
    db.create_all()

@app.route("/")
def checkout():
    ref = request.args.get("ref")
    if ref:
        partner = Partner.query.filter_by(ref_code=ref.strip().upper()).first()
        if partner:
            session["ref_code"] = partner.ref_code
    return render_template(
        "checkout.html",
        plans=PLANS,
        ref_code=session.get("ref_code", ""),
        rzp_key=RAZORPAY_KEY_ID,
    )

@app.route("/create-order", methods=["POST"])
def create_order():
    try:
        data = request.json
        plan_key = data.get("plan_key")
        if plan_key not in PLANS:
            return jsonify({"error": "Invalid plan selected"}), 400

        plan = PLANS[plan_key]
        amount_paise = plan["price"] * 100

        raw_ref = (data.get("ref_code") or session.get("ref_code") or "DIRECT").strip().upper()
        partner = Partner.query.filter_by(ref_code=raw_ref).first()
        verified_ref = partner.ref_code if partner else "DIRECT"

        order = client.order.create({
            "amount": amount_paise,
            "currency": "INR",
            "payment_capture": 1,
            "notes": {
                "salesperson_code": verified_ref,
                "plan": plan["name"],
                "client_name": data.get("client_name", "")
            }
        })
        return jsonify({"order_id": order["id"], "amount": amount_paise, "verified_ref": verified_ref})
    except Exception as e:
        print("RAZORPAY ERROR:", str(e))
        return jsonify({"error": str(e)}), 500

@app.route("/verify-payment", methods=["POST"])
def verify_payment():
    data = request.json
    order_id = data.get("razorpay_order_id", "")
    payment_id = data.get("razorpay_payment_id", "")
    signature = data.get("razorpay_signature", "")

    body = f"{order_id}|{payment_id}".encode("utf-8")
    expected_sig = hmac.new(RAZORPAY_KEY_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig, signature):
        return jsonify({"status": "failed", "message": "Signature verification failed!"}), 400

    if Deal.query.filter_by(razorpay_payment_id=payment_id).first():
        return jsonify({"status": "success"})

    plan = PLANS.get(data.get("plan_key"), {"name": "Custom", "price": 0})
    ref_code = data.get("verified_ref", "DIRECT")
    partner = Partner.query.filter_by(ref_code=ref_code).first()

    comm_rate = partner.commission_rate if partner else 0.0
    comm_amount = round(plan["price"] * comm_rate, 2)

    new_deal = Deal(
        client_name=data["client_name"],
        client_phone=data["client_phone"],
        client_email=data["client_email"],
        plan_name=plan["name"],
        amount_paid=plan["price"],
        ref_code=ref_code,
        commission_amount=comm_amount,
        razorpay_order_id=order_id,
        razorpay_payment_id=payment_id,
    )
    db.session.add(new_deal)
    db.session.commit()
    return jsonify({"status": "success"})

@app.route("/partner/login", methods=["GET", "POST"])
def partner_login():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        password = request.form["password"]
        partner = Partner.query.filter_by(email=email).first()
        if partner and check_password_hash(partner.password_hash, password):
            session["partner_id"] = partner.id
            return redirect(url_for("partner_dashboard"))
        return render_template("login.html", error="Invalid email or password")
    return render_template("login.html")

@app.route("/partner/dashboard")
def partner_dashboard():
    if "partner_id" not in session:
        return redirect(url_for("partner_login"))
    partner = Partner.query.get(session["partner_id"])
    deals = Deal.query.filter_by(ref_code=partner.ref_code).order_by(Deal.id.desc()).all()
    total_earned = sum(d.commission_amount for d in deals)
    pending_payout = sum(d.commission_amount for d in deals if d.payout_status == "Pending")
    return render_template(
        "partner_dashboard.html",
        partner=partner,
        deals=deals,
        total_earned=total_earned,
        pending_payout=pending_payout,
    )

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST" and "admin_pass" in request.form:
        if request.form["admin_pass"] == ADMIN_PASSWORD:
            session["is_admin"] = True
    if not session.get("is_admin"):
        return render_template("admin_login.html")

    partners = Partner.query.all()
    deals = Deal.query.order_by(Deal.id.desc()).all()
    return render_template("admin.html", partners=partners, deals=deals)

@app.route("/admin/add-partner", methods=["POST"])
def add_partner():
    if not session.get("is_admin"):
        return redirect(url_for("admin"))
    new_p = Partner(
        name=request.form["name"],
        email=request.form["email"].strip().lower(),
        password_hash=generate_password_hash(request.form["password"]),
        ref_code=request.form["ref_code"].strip().upper(),
        upi_id=request.form["upi_id"].strip(),
        commission_rate=float(request.form["commission_rate"]) / 100.0,
    )
    db.session.add(new_p)
    db.session.commit()
    return redirect(url_for("admin"))

@app.route("/admin/mark-paid/<int:deal_id>", methods=["POST"])
def mark_paid(deal_id):
    if not session.get("is_admin"):
        return redirect(url_for("admin"))
    deal = Deal.query.get_or_404(deal_id)
    deal.payout_status = "Paid"
    db.session.commit()
    return redirect(url_for("admin"))
import math

PLANS = {
    "starter": {"name": "Starter Plan", "price": 7999},
    "basic": {"name": "Basic Plan", "price": 14999},
    "standard": {"name": "Standard Plan", "price": 29999},
    "professional": {"name": "Professional Plan", "price": 59999},
    "premium": {"name": "Premium Plan", "price": 149999},
    "maint_basic": {"name": "Maintenance - Basic (Monthly)", "price": 999},
    "maint_standard": {"name": "Maintenance - Standard (Monthly)", "price": 2499},
    "maint_premium": {"name": "Maintenance - Premium (Monthly)", "price": 4999},
}

@app.route("/create-order", methods=["POST"])
def create_order():
    try:
        data = request.json
        plan_key = data.get("plan_key")
        pay_type = data.get("pay_type", "full")  # "full" or "half"

        if plan_key not in PLANS:
            return jsonify({"error": "Invalid plan selected"}), 400

        plan = PLANS[plan_key]
        base_price = plan["price"]

        # Server locks the exact amount (100% or 50% advance)
        if pay_type == "half":
            final_price = math.ceil(base_price / 2)
            plan_label = f"{plan['name']} (50% Advance)"
        else:
            final_price = base_price
            plan_label = f"{plan['name']} (Full Payment)"

        amount_paise = final_price * 100

        raw_ref = (data.get("ref_code") or session.get("ref_code") or "DIRECT").strip().upper()
        partner = Partner.query.filter_by(ref_code=raw_ref).first()
        verified_ref = partner.ref_code if partner else "DIRECT"

        order = client.order.create({
            "amount": amount_paise,
            "currency": "INR",
            "payment_capture": 1,
            "notes": {
                "salesperson_code": verified_ref,
                "plan": plan_label,
                "client_name": data.get("client_name", "")
            }
        })
        return jsonify({
            "order_id": order["id"],
            "amount": amount_paise,
            "final_price": final_price,
            "plan_label": plan_label,
            "verified_ref": verified_ref
        })
    except Exception as e:
        print("RAZORPAY ERROR:", str(e))
        return jsonify({"error": str(e)}), 500

@app.route("/verify-payment", methods=["POST"])
def verify_payment():
    data = request.json
    order_id = data.get("razorpay_order_id", "")
    payment_id = data.get("razorpay_payment_id", "")
    signature = data.get("razorpay_signature", "")

    body = f"{order_id}|{payment_id}".encode("utf-8")
    expected_sig = hmac.new(RAZORPAY_KEY_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig, signature):
        return jsonify({"status": "failed", "message": "Signature verification failed!"}), 400

    if Deal.query.filter_by(razorpay_payment_id=payment_id).first():
        return jsonify({"status": "success"})

    plan = PLANS.get(data.get("plan_key"), {"name": "Custom", "price": 0})
    pay_type = data.get("pay_type", "full")
    actual_paid = math.ceil(plan["price"] / 2) if pay_type == "half" else plan["price"]
    plan_label = f"{plan['name']} (50% Advance)" if pay_type == "half" else f"{plan['name']} (Full)"

    ref_code = data.get("verified_ref", "DIRECT")
    partner = Partner.query.filter_by(ref_code=ref_code).first()

    # Commission calculated on net settled amount (after 2.36% Razorpay fee)
    net_received = actual_paid * 0.9764
    comm_rate = partner.commission_rate if partner else 0.0
    comm_amount = round(net_received * comm_rate, 2)

    new_deal = Deal(
        client_name=data["client_name"],
        client_phone=data["client_phone"],
        client_email=data["client_email"],
        plan_name=plan_label,
        amount_paid=actual_paid,
        ref_code=ref_code,
        commission_amount=comm_amount,
        razorpay_order_id=order_id,
        razorpay_payment_id=payment_id,
    )
    db.session.add(new_deal)
    db.session.commit()
    return jsonify({"status": "success"})

if __name__ == "__main__":
    app.run(debug=True)
