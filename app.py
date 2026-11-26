from datetime import datetime, timezone
from functools import wraps
import hmac
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from bson.objectid import ObjectId
from dotenv import load_dotenv
from flask import Flask, abort, flash, redirect, render_template, request, send_file, session, url_for
from flask_pymongo import PyMongo
from openai import OpenAI
from PIL import Image, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()
app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-this-before-deployment")
app.config["MONGO_URI"] = os.environ.get("MONGO_URI", "mongodb://localhost:27017/gpm_maintenance")
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024
mongo = PyMongo(app)

STATUSES = ["Open", "In Review", "Scheduled", "In Progress", "Completed"]
PRIORITIES = ["Low", "Normal", "High", "Urgent"]
CATEGORIES = ["Electrical", "Plumbing", "HVAC", "Structural", "Cleaning", "IT & Equipment", "Grounds & Safety", "Other"]


def now_utc():
    return datetime.now(timezone.utc)


def signed_in_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Admin sign-in is required.", "error")
            return redirect(url_for("admin_login"))
        if session.get("role") != "admin":
            flash("This area is for maintenance administrators.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def remember_user(user):
    session.clear()
    session["user_id"] = str(user["_id"])
    session["name"] = user.get("name", "User")
    session["email"] = user["email"]
    session["role"] = user.get("role", "user")


def ensure_configured_admin():
    email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "")
    if not email or not password:
        return None
    user = mongo.db.users.find_one({"email": email})
    if user:
        if user.get("role") != "admin":
            mongo.db.users.update_one({"_id": user["_id"]}, {"$set": {"role": "admin"}})
            user["role"] = "admin"
        return user
    result = mongo.db.users.insert_one({
        "name": "GPM Maintenance Admin", "email": email,
        "password_hash": generate_password_hash(password), "role": "admin",
        "created_at": now_utc(),
    })
    return mongo.db.users.find_one({"_id": result.inserted_id})


def local_triage(title, description):
    text = (title + " " + description).lower()
    category_terms = {
        "Electrical": ["electric", "power", "outlet", "socket", "light", "wire", "circuit", "sparking"],
        "Plumbing": ["leak", "water", "tap", "faucet", "toilet", "drain", "pipe", "flush", "flood"],
        "HVAC": ["air conditioner", "ac unit", "heating", "cooling", "vent", "thermostat", "fan", "temperature"],
        "Structural": ["door", "window", "roof", "wall", "ceiling", "floor", "crack", "hinge", "stairs"],
        "Cleaning": ["clean", "trash", "garbage", "spill", "dirty", "pest", "rubbish"],
        "IT & Equipment": ["computer", "printer", "projector", "network", "wifi", "equipment", "device", "screen"],
        "Grounds & Safety": ["fire", "smoke", "security", "unsafe", "trip hazard", "tree", "path", "parking", "exposed wire"],
    }
    category = next((name for name, terms in category_terms.items() if any(term in text for term in terms)), "Other")
    urgent_terms = ["fire", "smoke", "sparking", "electrical shock", "gas leak", "flood", "collapsed", "exposed wire"]
    high_terms = ["leak", "not working", "broken", "unsafe", "no power", "blocked", "overflow", "stuck"]
    if any(term in text for term in urgent_terms):
        priority = "Urgent"
        note = "Keep people away from the affected area and contact campus emergency or facilities staff immediately."
    elif any(term in text for term in high_terms):
        priority = "High"
        note = "Restrict use of the affected equipment or area until a staff member has reviewed it."
    else:
        priority = "Normal"
        note = "A maintenance staff member should review the report and confirm the next step."
    return {"category": category, "suggested_priority": priority,
            "summary": "A preliminary maintenance review is available.",
            "safety_note": note, "source": "Basic guidance"}


def ai_triage(title, description, location, reported_priority):
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return local_triage(title, description)
    try:
        client = OpenAI(api_key=api_key)
        result = client.responses.create(
            model=os.environ.get("OPENAI_MODEL", "gpt-6.2-astra"),
            instructions=("You assist a college facilities desk. Triage maintenance reports conservatively. "
                          "Never claim an issue is safe. This is advice only; staff make all decisions. "
                          "Return only JSON with category (choose exactly one: Electrical, Plumbing, HVAC, Structural, "
                          "Cleaning, IT & Equipment, Grounds & Safety, Other), suggested_priority "
                          "(Low, Normal, High, or Urgent), summary (one short sentence), and safety_note "
                          "(one brief precaution or 'No special precaution identified')."),
            input=f"Title: {title}\nLocation: {location or 'not provided'}\nDescription: {description}\nRequester priority: {reported_priority}",
        )
        raw = result.output_text.strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(match.group(0) if match else raw)
        priority = data.get("suggested_priority", "Normal")
        category = data.get("category", "Other")
        if priority not in PRIORITIES:
            priority = "Normal"
        if category not in CATEGORIES:
            category = "Other"
        return {"category": category, "suggested_priority": priority,
                "summary": str(data.get("summary", "A preliminary maintenance review is available."))[:350],
                "safety_note": str(data.get("safety_note", "Have staff review the issue."))[:350],
                "source": "AI assisted"}
    except Exception:
        fallback = local_triage(title, description)
        fallback["source"] = "Basic guidance (AI service unavailable)"
        return fallback


def upload_directory():
    configured = os.environ.get("UPLOAD_FOLDER", "").strip()
    folder = Path(configured) if configured else Path(app.instance_path) / "uploads"
    if not folder.is_absolute():
        folder = Path(app.root_path) / folder
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def save_evidence(files):
    evidence = []
    upload_dir = upload_directory()
    try:
        for uploaded in files:
            if not uploaded or not uploaded.filename:
                continue
            if len(evidence) >= 5:
                raise ValueError("You can attach up to 5 photos per request.")
            uploaded.stream.seek(0)
            image = Image.open(uploaded.stream)
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Upload JPG, PNG, or WEBP photos only.")
            if image.width * image.height > 25_000_000:
                raise ValueError("Each photo must be 25 megapixels or smaller.")
            image.verify()
            uploaded.stream.seek(0)
            image = Image.open(uploaded.stream)
            image.thumbnail((2400, 2400))
            clean_image = image.convert("RGB")
            filename = f"{uuid4().hex}.jpg"
            clean_image.save(upload_dir / filename, format="JPEG", quality=88, optimize=True)
            evidence.append(filename)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        for filename in evidence:
            (upload_dir / filename).unlink(missing_ok=True)
        raise ValueError("One of those files is not a readable image. Please choose a JPG, PNG, or WEBP photo.") from exc
    except Exception:
        for filename in evidence:
            (upload_dir / filename).unlink(missing_ok=True)
        raise
    return evidence


@app.context_processor
def inject_app_state():
    return {"ai_enabled": bool(os.environ.get("OPENAI_API_KEY", "").strip())}


@app.get("/")
def index():
    if session.get("user_id"):
        return redirect(url_for("admin_dashboard" if session.get("role") == "admin" else "dashboard"))
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not name or not email or len(password) < 8:
            flash("Enter your name and email, and use a password with at least 8 characters.", "error")
            return render_template("register.html")
        if mongo.db.users.find_one({"email": email}):
            flash("An account with that email already exists.", "error")
            return render_template("register.html")
        result = mongo.db.users.insert_one({
            "name": name, "email": email,
            "password_hash": generate_password_hash(password), "role": "user", "created_at": now_utc(),
        })
        remember_user({"_id": result.inserted_id, "name": name, "email": email, "role": "user"})
        return redirect(url_for("dashboard"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = mongo.db.users.find_one({"email": email})
        if user and check_password_hash(user.get("password_hash", ""), password):
            remember_user(user)
            return redirect(url_for("admin_dashboard" if user.get("role") == "admin" else "dashboard"))
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")


@app.route("/admin/register", methods=["GET", "POST"])
def admin_register():
    if request.method == "POST":
        invite = request.form.get("invite_code", "")
        expected = os.environ.get("ADMIN_REGISTRATION_KEY", "")
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not expected or not hmac.compare_digest(invite, expected):
            flash("The admin invite code is not valid.", "error")
        elif not name or not email or len(password) < 8:
            flash("Enter your name and email, and use a password with at least 8 characters.", "error")
        elif mongo.db.users.find_one({"email": email}):
            flash("An account with that email already exists.", "error")
        else:
            result = mongo.db.users.insert_one({
                "name": name, "email": email,
                "password_hash": generate_password_hash(password),
                "role": "admin", "created_at": now_utc(),
            })
            admin = mongo.db.users.find_one({"_id": result.inserted_id})
            remember_user(admin)
            flash("Admin account created. Welcome to the operations portal.", "success")
            return redirect(url_for("admin_dashboard"))
    return render_template("admin_register.html")


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        user = ensure_configured_admin()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = mongo.db.users.find_one({"email": email})
        if user and user.get("role") == "admin" and check_password_hash(user.get("password_hash", ""), password):
            remember_user(user)
            return redirect(url_for("admin_dashboard"))
        flash("Admin email or password is incorrect. Check the configured admin account.", "error")
    return render_template("admin_login.html")


@app.get("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("index"))


@app.get("/dashboard")
@signed_in_required
def dashboard():
    uid = session["user_id"]
    equipment_count = mongo.db.equipment.count_documents({"user_id": uid})
    requests_count = mongo.db.requests.count_documents({"user_id": uid})
    active_count = mongo.db.requests.count_documents({"user_id": uid, "status": {"$ne": "Completed"}})
    completed_count = mongo.db.requests.count_documents({"user_id": uid, "status": "Completed"})
    recent = list(mongo.db.requests.find({"user_id": uid}).sort("created_at", -1).limit(5))
    return render_template("dashboard.html", equipment_count=equipment_count, requests_count=requests_count,
                           active_count=active_count, completed_count=completed_count, recent=recent)


@app.route("/equipment", methods=["GET", "POST"])
@signed_in_required
def equipment():
    uid = session["user_id"]
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        location = request.form.get("location", "").strip()
        asset_tag = request.form.get("asset_tag", "").strip()
        if not name:
            flash("Equipment name is required.", "error")
        else:
            mongo.db.equipment.insert_one({"user_id": uid, "name": name, "location": location,
                "asset_tag": asset_tag, "created_at": now_utc()})
            flash("Equipment added.", "success")
            return redirect(url_for("equipment"))
    items = list(mongo.db.equipment.find({"user_id": uid}).sort("created_at", -1))
    return render_template("equipment.html", equipment=items)


@app.route("/requests", methods=["GET", "POST"])
@signed_in_required
def maintenance_requests():
    uid = session["user_id"]
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        location = request.form.get("location", "").strip()
        priority = request.form.get("priority", "Normal")
        description = request.form.get("description", "").strip()
        if priority not in PRIORITIES:
            priority = "Normal"
        if not title or not description:
            flash("Add a short title and describe the issue.", "error")
        else:
            try:
                evidence = save_evidence(request.files.getlist("photos"))
            except ValueError as exc:
                flash(str(exc), "error")
                items = list(mongo.db.requests.find({"user_id": uid}).sort("created_at", -1))
                return render_template("requests.html", requests=items)
            triage = ai_triage(title, description, location, priority)
            created = now_utc()
            doc = {"user_id": uid, "reporter_name": session.get("name", "User"),
                "title": title, "location": location, "priority": triage["suggested_priority"],
                "reported_priority": priority, "category": triage["category"],
                "description": description, "evidence": evidence,
                "status": "Open", "assigned_to": "", "eta": "",
                "ai_assessment": triage, "created_at": created,
                "timeline": [{"status": "Open", "message": f"{triage['source']} initially classified this as {triage['category']} with {triage['suggested_priority']} priority. The facilities team will review it.",
                              "actor": session.get("name", "User"), "actor_role": "Requester", "at": created}]}
            mongo.db.requests.insert_one(doc)
            flash("Request submitted with its evidence. Follow staff updates in the activity history.", "success")
            return redirect(url_for("maintenance_requests"))
    items = list(mongo.db.requests.find({"user_id": uid}).sort("created_at", -1))
    return render_template("requests.html", requests=items)


@app.get("/requests/<request_id>/photo/<filename>")
@signed_in_required
def request_photo(request_id, filename):
    if not ObjectId.is_valid(request_id) or not re.fullmatch(r"[a-f0-9]{32}\.jpg", filename):
        abort(404)
    ticket = mongo.db.requests.find_one({"_id": ObjectId(request_id)})
    if not ticket or filename not in ticket.get("evidence", []):
        abort(404)
    if session.get("role") != "admin" and ticket.get("user_id") != session.get("user_id"):
        abort(404)
    image_path = upload_directory() / filename
    if not image_path.is_file():
        abort(404)
    return send_file(image_path, mimetype="image/jpeg", download_name="maintenance-evidence.jpg")


@app.get("/admin")
@admin_required
def admin_dashboard():
    status_filter = request.args.get("status", "All")
    query = {} if status_filter == "All" or status_filter not in STATUSES else {"status": status_filter}
    items = list(mongo.db.requests.find(query).sort("created_at", -1).limit(100))
    users = {u["_id"]: u for u in mongo.db.users.find({"_id": {"$in": [ObjectId(x["user_id"]) for x in items if ObjectId.is_valid(x.get("user_id", ""))]}})}
    for item in items:
        owner = users.get(ObjectId(item["user_id"])) if ObjectId.is_valid(item.get("user_id", "")) else None
        item["reporter_name"] = item.get("reporter_name") or (owner or {}).get("name", "Unknown")
        item["reporter_email"] = (owner or {}).get("email", "")
    counts = {status: mongo.db.requests.count_documents({"status": status}) for status in STATUSES}
    return render_template("admin_dashboard.html", requests=items, counts=counts, statuses=STATUSES, status_filter=status_filter)


@app.post("/admin/requests/<request_id>/update")
@admin_required
def admin_update_request(request_id):
    if not ObjectId.is_valid(request_id):
        flash("That request could not be found.", "error")
        return redirect(url_for("admin_dashboard"))
    ticket = mongo.db.requests.find_one({"_id": ObjectId(request_id)})
    if not ticket:
        flash("That request could not be found.", "error")
        return redirect(url_for("admin_dashboard"))
    status = request.form.get("status", ticket.get("status", "Open"))
    priority = request.form.get("priority", ticket.get("priority", "Normal"))
    category = request.form.get("category", ticket.get("category", "Other"))
    if status not in STATUSES:
        status = ticket.get("status", "Open")
    if priority not in PRIORITIES:
        priority = ticket.get("priority", "Normal")
    if category not in CATEGORIES:
        category = ticket.get("category", "Other")
    assigned_to = request.form.get("assigned_to", "").strip()[:100]
    eta = request.form.get("eta", "").strip()[:20]
    message = request.form.get("public_update", "").strip()[:500]
    if not message:
        message = f"Request status updated to {status}." if status != ticket.get("status") else "Request details reviewed by the facilities team."
    event = {"status": status, "message": message, "actor": session.get("name", "Admin"),
             "actor_role": "Facilities team", "at": now_utc()}
    mongo.db.requests.update_one({"_id": ticket["_id"]}, {"$set": {
        "status": status, "priority": priority, "category": category, "assigned_to": assigned_to, "eta": eta,
        "updated_at": now_utc(),
    }, "$push": {"timeline": event}})
    flash("Request updated. The requester can see the update in their activity history.", "success")
    return redirect(url_for("admin_dashboard", status=request.args.get("status", "All")))


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "0") == "1")
