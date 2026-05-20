from flask import Flask, jsonify, request, render_template, redirect, url_for
from flask_cors import CORS
import paho.mqtt.client as mqtt
import json
import threading
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import os
from dotenv import load_dotenv
import sqlite3
import uuid
import math
import time
import secrets
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from flask import session
from flask_socketio import SocketIO
load_dotenv()

app = Flask(__name__)
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')
app.secret_key = os.getenv("SECRET_KEY", secrets.token_hex(16))

# ---------------- SECURITY DECORATOR ----------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_email' not in session:
            return jsonify({"success": False, "message": "Unauthorized. Please log in."}), 401
        return f(*args, **kwargs)
    return decorated_function

MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT = 1883
TOPIC_COMMAND = "rover/command"
TOPIC_STATUS = "rover/status"
TOPIC_GPS = "rover/gps"
TOPIC_WAYPOINT = "rover/waypoint"

# ---------------- EMAIL SETTINGS ----------------
SMTP_SERVER = "smtp.gmail.com"  # Using Gmail by default
SMTP_PORT = 587
# IMPORTANT: Put your email here, and use an "App Password" (not your normal password)
SENDER_EMAIL = os.getenv("SENDER_EMAIL")
SENDER_PASSWORD   = os.getenv("SENDER_PASSWORD")

robot_state = {
    "status": "stopped",
    "is_connected": False,
    "last_command": None,
    "battery": 87,
    "signal": "Strong",
    "temperature": 35,
    "speed": 0,
    "mode": "manual",
    "gps": {
        "latitude": 37.7749,
        "longitude": -122.4194,
        "locked": False,
        "satellites": 0
    },
    "waypoint": {
        "active": False,
        "target_lat": None,
        "target_lon": None,
        "distance_m": None
    }
}

# Lock for thread-safe state updates
state_lock = threading.Lock()

# ---------------- DATABASE INIT ----------------
def init_db():
    conn = sqlite3.connect('delibot.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, password TEXT, name TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS deliveries
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, tracking_id TEXT UNIQUE, sender_email TEXT, 
                  recipient_email TEXT, status TEXT, created_at REAL, package_name TEXT)''')
    conn.commit()
    conn.close()

init_db()

# ---------------- DISTANCE & ETA HELPER ----------------
def calculate_eta(current_lat, current_lon, target_lat, target_lon):
    if None in (current_lat, current_lon, target_lat, target_lon):
        return None, None
    # Haversine formula
    R = 6371e3 # metres
    phi1 = math.radians(current_lat)
    phi2 = math.radians(target_lat)
    delta_phi = math.radians(target_lat - current_lat)
    delta_lambda = math.radians(target_lon - current_lon)
    a = math.sin(delta_phi/2.0)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda/2.0)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    distance_m = R * c
    
    # Assume speed of 1.5 m/s
    speed_m_s = 1.5
    eta_seconds = distance_m / speed_m_s
    eta_minutes = int(eta_seconds / 60)
    return round(distance_m, 1), eta_minutes

# ---------------- MQTT CALLBACKS ----------------

def on_connect(client, userdata, flags, rc):
    print(f"MQTT Connected with result code {rc}")
    client.subscribe(TOPIC_STATUS)
    client.subscribe(TOPIC_GPS)

def on_message(client, userdata, msg):
    try:
        payload = msg.payload.decode()
        data = json.loads(payload)
        
        with state_lock:
            if msg.topic == TOPIC_GPS:
                robot_state["gps"]["latitude"] = data.get("lat", 0)
                robot_state["gps"]["longitude"] = data.get("lng", 0)
                robot_state["gps"]["locked"] = True
            elif msg.topic == TOPIC_STATUS:
                if "event" in data:
                    if data["event"] == "waypoint_reached":
                        robot_state["waypoint"]["active"] = False
                        robot_state["waypoint"]["distance_m"] = data.get("distance_m", 0)
                        robot_state["status"] = "waypoint_reached"
                elif "mode" in data:
                    robot_state["mode"] = data["mode"]
                    robot_state["waypoint"]["target_lat"] = data.get("targetLat")
                    robot_state["waypoint"]["target_lon"] = data.get("targetLon")
                    robot_state["waypoint"]["active"] = True
                    
            # Calculate live ETA before emitting
            if robot_state["waypoint"]["active"] and robot_state["gps"]["locked"]:
                dist, eta = calculate_eta(
                    robot_state["gps"]["latitude"], robot_state["gps"]["longitude"],
                    robot_state["waypoint"]["target_lat"], robot_state["waypoint"]["target_lon"]
                )
                if dist is not None:
                    robot_state["waypoint"]["distance_m"] = dist
                    robot_state["waypoint"]["eta_mins"] = eta
                    
            # Push real-time state to all connected clients
            socketio.emit('state_update', robot_state)
        
        print(f"State updated from {msg.topic}")
    except Exception as e:
        print(f"MQTT message error: {e}")

# ---------------- MQTT CLIENT ----------------

mqtt_client = mqtt.Client()
mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message
mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)

threading.Thread(target=mqtt_client.loop_forever, daemon=True).start()

# ---------------- EMAIL FUNCTION ----------------
def send_email(to_email, subject, body_plain, body_html=None):
    print(f"Attempting to send email to {to_email}...")
    try:
        msg = MIMEMultipart('alternative')
        msg['From'] = SENDER_EMAIL
        msg['To'] = to_email
        msg['Subject'] = subject
        
        # Attach plain text and HTML
        msg.attach(MIMEText(body_plain, 'plain'))
        if body_html:
            msg.attach(MIMEText(body_html, 'html'))
        
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.send_message(msg)
        server.quit()
        
        print(f"✅ Real email successfully sent to {to_email}")
        return True
    except Exception as e:
        print(f"❌ Failed to send email to {to_email}. Error: {e}")
        return False

# ---------------- SMS FUNCTION (MOCK) ----------------
def send_sms(phone_number, message):
    # Here you would use the Twilio API
    # e.g., client.messages.create(body=message, from_=TWILIO_PHONE, to=phone_number)
    print("\n" + "="*50)
    print("📱 MOCK SMS NOTIFICATION")
    print(f"To:      {phone_number}")
    print(f"Message: {message}")
    print("="*50 + "\n")
    return True

# ================= ROUTES ================

@app.route("/", methods=["GET"])
def index():
    return render_template("interface2.html")

@app.route("/admin", methods=["GET"])
def admin_page():
    if 'user_email' not in session:
        return redirect("/")
    return render_template("admin.html")

@app.route("/api/admin/deliveries", methods=["GET"])
@login_required
def get_all_deliveries():
    user_email = session.get('user_email')
    
    conn = sqlite3.connect('delibot.db', timeout=10)
    conn.row_factory = sqlite3.Row  # This allows us to access columns by name
    c = conn.cursor()
    # Filter the deliveries so the user only sees what they sent!
    c.execute("SELECT * FROM deliveries WHERE sender_email=? ORDER BY created_at DESC", (user_email,))
    rows = c.fetchall()
    conn.close()
    
    # Convert rows to a list of dicts
    deliveries = [dict(row) for row in rows]
    return jsonify(deliveries)

@app.route("/track/<tracking_id>", methods=["GET"])
def track_package(tracking_id):
    # Verify tracking ID exists in DB
    conn = sqlite3.connect('delibot.db')
    c = conn.cursor()
    c.execute("SELECT * FROM deliveries WHERE tracking_id=?", (tracking_id,))
    delivery = c.fetchone()
    conn.close()
    
    if not delivery:
        return "Invalid or expired tracking link.", 404
        
    return render_template("interface.html", tracking_id=tracking_id)

@app.route("/api/auth/login", methods=["POST"])
def login_new_user():
    data = request.json
    email = data.get("email", "")
    password = data.get("password", "")
    
    conn = sqlite3.connect('delibot.db', timeout=10)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM users WHERE email=?", (email,))
    user = c.fetchone()
    conn.close()
    
    if not user or not check_password_hash(user['password'], password):
        return jsonify({"success": False, "message": "Invalid email or password"}), 401
    
    # Secure server-side session
    session['user_email'] = user['email']
    session['user_name'] = user['name']
    
    subject = "DeliBot - Welcome Back"
    body_plain = "Thank you for choosing DeliBot. We are glad to see you logging in to our secure delivery system again!"
    threading.Thread(target=send_email, args=(email, subject, body_plain)).start()
    
    return jsonify({"success": True, "message": "Login successful"})

@app.route("/api/auth/register", methods=["POST"])
def register_new_user():
    data = request.json
    email = data.get("email", "")
    password = data.get("password", "mock")
    name = data.get("name", "User")
    
    if len(password) < 8:
        return jsonify({"success": False, "message": "Password must be at least 8 characters"}), 400
        
    hashed_password = generate_password_hash(password)
    
    try:
        conn = sqlite3.connect('delibot.db', timeout=10)
        c = conn.cursor()
        c.execute("INSERT INTO users (email, password, name) VALUES (?, ?, ?)", (email, hashed_password, name))
        conn.commit()
        conn.close()
        
        # Secure server-side session auto-login
        session['user_email'] = email
        session['user_name'] = name
        
        subject = "DeliBot - Registration Successful"
        body_plain = "Thank you for choosing DeliBot. Your registration was successful!"
        body_html = f"""
        <html>
          <body style="font-family: Arial, sans-serif; background-color: #0f172a; color: white; padding: 20px;">
            <div style="background-color: #1e293b; padding: 30px; border-radius: 15px; border: 1px solid #6366f1;">
                <h2 style="color: #10b981;">Welcome to DeliBot, {name}! 🤖</h2>
                <p style="color: #f8fafc;">Your registration was successful and you are now part of our fast, autonomous delivery network.</p>
                <p style="color: #94a3b8;">Get ready to ship packages at the speed of light.</p>
            </div>
          </body>
        </html>
        """
        threading.Thread(target=send_email, args=(email, subject, body_plain, body_html)).start()
        
        return jsonify({"success": True, "message": "Registration successful"})
    except sqlite3.IntegrityError:
        return jsonify({"success": False, "message": "Email already exists"}), 400

@app.route("/api/delivery/send", methods=["POST"])
@login_required
def send_delivery():
    data = request.json
    recipient_email = data.get("recipient_email", "")
    package_name = data.get("package_name", "A Package")
    # Grab sender directly from their secure session cookie
    sender_email = session.get('user_email', 'unknown@example.com')
    recipient_phone = "+1234567890" # Mock phone number
    
    if not recipient_email:
        return jsonify({"success": False, "message": "Recipient email is required"}), 400
    
    # Generate unique tracking ID
    tracking_id = str(uuid.uuid4())[:8]
    
    conn = sqlite3.connect('delibot.db', timeout=10)
    c = conn.cursor()
    c.execute("INSERT INTO deliveries (tracking_id, sender_email, recipient_email, status, created_at, package_name) VALUES (?, ?, ?, ?, ?, ?)",
              (tracking_id, sender_email, recipient_email, "dispatched", time.time(), package_name))
    conn.commit()
    conn.close()
    
    tracking_link = f"{request.host_url}track/{tracking_id}"
    
    subject = "DeliBot - Your Package is on the Way!"
    body_plain = f"Track your package here: {tracking_link}"
    body_html = f"""
    <html>
      <body style="font-family: Arial, sans-serif; background-color: #0f172a; color: white; padding: 20px;">
        <div style="background-color: #1e293b; padding: 30px; border-radius: 15px; text-align: center; border: 1px solid #10b981;">
            <h1 style="color: #10b981; margin-bottom: 5px;">📦 {package_name} Dispatched!</h1>
            <p style="font-size: 16px; color: #f8fafc;">You are receiving a delivery from <strong>{sender_email}</strong>.</p>
            <p style="font-size: 14px; color: #94a3b8;">It is currently en route to your location via DeliBot.</p>
            <br>
            <a href="{tracking_link}" style="background: linear-gradient(135deg, #10b981 0%, #059669 100%); color: white; padding: 15px 30px; text-decoration: none; border-radius: 10px; font-weight: bold; font-size: 16px; display: inline-block;">Track & Control Robot</a>
            <p style="margin-top: 30px; font-size: 12px; color: #64748b;">The DeliBot Automated Dispatch System</p>
        </div>
      </body>
    </html>
    """
    threading.Thread(target=send_email, args=(recipient_email, subject, body_plain, body_html)).start()
    
    # Trigger mock SMS
    sms_msg = f"DeliBot: Your package is on the way! Track here: {tracking_link}"
    threading.Thread(target=send_sms, args=(recipient_phone, sms_msg)).start()
    
    return jsonify({"success": True, "message": "Delivery initialized, recipient notified.", "tracking_id": tracking_id})

# --- ALL EXISTING API ROUTES FOR ROBOT CONTROL ---

@app.route("/api/status", methods=["GET"])
def get_status():
    with state_lock:
        if robot_state["waypoint"]["active"] and robot_state["gps"]["locked"]:
            dist, eta = calculate_eta(
                robot_state["gps"]["latitude"], robot_state["gps"]["longitude"],
                robot_state["waypoint"]["target_lat"], robot_state["waypoint"]["target_lon"]
            )
            if dist is not None:
                robot_state["waypoint"]["distance_m"] = dist
                robot_state["waypoint"]["eta_mins"] = eta
                
        return jsonify(robot_state)

@app.route("/api/command", methods=["POST"])
def send_command():
    """Send manual movement commands"""
    data = request.json
    action = data.get("action")
    
    valid = ["forward", "backward", "left", "right", "stop"]
    if action not in valid:
        return jsonify({"success": False, "message": "Invalid action"}), 400
    
    mqtt_client.publish(TOPIC_COMMAND, action)
    
    with state_lock:
        robot_state["last_command"] = action
        robot_state["status"] = action
        robot_state["mode"] = "manual"
        robot_state["waypoint"]["active"] = False
    
    return jsonify({"success": True, "message": f"Command {action} sent"})

@app.route("/api/waypoint", methods=["POST"])
def send_waypoint():
    """Send waypoint navigation command"""
    data = request.json
    lat = data.get("latitude")
    lng = data.get("longitude")
    
    if lat is None or lng is None:
        return jsonify({"success": False, "message": "Invalid coordinates"}), 400
    
    # Create waypoint command
    waypoint_json = json.dumps({"lat": lat, "lng": lng})
    waypoint_cmd = f"waypoint:{waypoint_json}"
    
    mqtt_client.publish(TOPIC_COMMAND, waypoint_cmd)
    
    with state_lock:
        robot_state["mode"] = "waypoint"
        robot_state["waypoint"]["target_lat"] = lat
        robot_state["waypoint"]["target_lon"] = lng
        robot_state["waypoint"]["active"] = True
    
    return jsonify({
        "success": True,
        "message": f"Navigating to {lat}, {lng}",
        "waypoint": {
            "lat": lat,
            "lng": lng
        }
    })

@app.route("/api/emergency-stop", methods=["POST"])
def emergency_stop():
    """Emergency stop"""
    mqtt_client.publish(TOPIC_COMMAND, "stop")
    
    with state_lock:
        robot_state["status"] = "emergency_stop"
        robot_state["waypoint"]["active"] = False
    
    return jsonify({"success": True, "message": "Emergency stop sent"})

@app.route("/api/gps-status", methods=["GET"])
def gps_status():
    """Get GPS lock status"""
    with state_lock:
        return jsonify({
            "locked": robot_state["gps"]["locked"],
            "latitude": robot_state["gps"]["latitude"],
            "longitude": robot_state["gps"]["longitude"],
            "satellites": robot_state["gps"]["satellites"]
        })
        
@app.route("/api/mode", methods=["POST"])
def set_mode():
    """Set robot operation mode: manual or waypoint"""
    data = request.json
    mode = data.get("mode")
    
    if mode not in ["manual", "waypoint"]:
        return jsonify({"success": False, "message": "Invalid mode"}), 400
    
    # Send mode command to robot
    mqtt_client.publish(TOPIC_COMMAND, f"mode:{mode}")
    
    with state_lock:
        robot_state["mode"] = mode
        if mode == "manual":
            robot_state["waypoint"]["active"] = False
    
    return jsonify({
        "success": True,
        "message": f"Mode set to {mode}",
        "mode": mode
    })

if __name__ == "__main__":
    print("Starting DeliBot Backend (v2) with WebSockets...")
    socketio.run(app, debug=True, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True)
