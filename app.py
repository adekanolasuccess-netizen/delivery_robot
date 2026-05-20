from flask import Flask, jsonify, request, render_template
from flask_cors import CORS
import paho.mqtt.client as mqtt
import json
import threading

app = Flask(__name__)
CORS(app)

MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT = 1883
TOPIC_COMMAND = "rover/command"
TOPIC_STATUS = "rover/status"
TOPIC_GPS = "rover/gps"
TOPIC_WAYPOINT = "rover/waypoint"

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
        
        print(f"State updated from {msg.topic}")
    except Exception as e:
        print(f"MQTT message error: {e}")

# ---------------- MQTT CLIENT ----------------

mqtt_client = mqtt.Client()
mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message
mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)

threading.Thread(target=mqtt_client.loop_forever, daemon=True).start()

# ================= ROUTES ================

@app.route("/", methods=["GET"])
def index():
    return render_template("interface.html")

@app.route("/api/status", methods=["GET"])
def get_status():
    with state_lock:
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
    print("Starting Flask GPS Navigation Backend...")
    app.run(debug=True, host="0.0.0.0", port=5000)