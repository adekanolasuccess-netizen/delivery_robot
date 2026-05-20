#include <ESP8266WiFi.h>
#include <PubSubClient.h>
#include <SoftwareSerial.h>
#include <TinyGPS++.h>
#include <Wire.h>
#include <HMC5883L.h>

// ===== WIFI LOGIN =====
const char* ssid = "iPhone";
const char* password = "Taiwo1234";

// ===== MQTT BROKER =====
const char* mqtt_server = "broker.hivemq.com";
WiFiClient espClient;
PubSubClient client(espClient);

#define TOPIC_COMMAND "rover/command"
#define TOPIC_STATUS "rover/status"
#define TOPIC_GPS "rover/gps"
#define TOPIC_WAYPOINT "rover/waypoint"

// ===== GPS MODULE (NEO-6M) =====
SoftwareSerial gpsSerial(D5, D6); // RX, TX
TinyGPSPlus gps;

// ===== COMPASS MODULE (HMC5883L) =====
HMC5883L compass;

// ===== MOTOR PINS (Brushless via ESC) =====
// Brushless motor ESC signal: PWM pin D4
int ESC_PIN = D4;  // GPIO2 - PWM for brushless motor speed control

// ===== SERVO PIN (Ackermann Steering) =====
// Servo for front wheel steering: PWM pin D8
int SERVO_PIN = D8;  // GPIO15 - PWM for steering servo

// ===== SERVO & MOTOR CONFIGURATION =====
const int SERVO_MIN = 1000;      // Full left (degrees -45)
const int SERVO_CENTER = 1500;   // Center (0 degrees)
const int SERVO_MAX = 2000;      // Full right (degrees +45)

const int ESC_MIN = 1000;        // ESC minimum throttle (stop)
const int ESC_IDLE = 1050;       // ESC idle (barely moving)
const int ESC_MAX = 2000;        // ESC maximum throttle

const int MOTOR_SPEED = 1300;    // Forward speed (1000-2000 range)
const int MOTOR_SPEED_SLOW = 1150; // Slow speed for turning

// ===== NAVIGATION PARAMETERS =====
const float WAYPOINT_THRESHOLD = 5.0;  // 5 meters = waypoint reached
const float TURN_DEADZONE = 5.0;       // Don't adjust steering if error < 5 degrees
const float TURN_GAIN = 15.0;          // Servo angle = bearing_error * TURN_GAIN (degrees)

// ===== NAVIGATION STATE =====
struct {
  float latitude;
  float longitude;
  float heading;           // From compass (0-360 degrees)
  float targetLat;
  float targetLon;
  bool isNavigating;
  bool isGPSLocked;
  String mode;             // "manual" or "waypoint"
  float distanceToTarget;
  float bearingToTarget;
} robotState = {0, 0, 0, 0, 0, false, false, "manual", 0, 0};

// ===== WAYPOINT TRACKING =====
float lastDistance = 999999.0;

// ===== PWM CONTROL FUNCTIONS =====
void setPWM(int pin, int microSeconds) {
  // ESP8266 PWM: use analogWrite with freq/duty conversion
  // For servo: 50Hz (20ms period), microSeconds maps to duty
  // For brushless ESC: similar approach
  analogWriteFreq(50);  // 50Hz for servos and ESC
  int duty = map(microSeconds, 0, 20000, 0, 1023);
  analogWrite(pin, duty);
}

// ===== SERVO FUNCTIONS =====
void setSteeringAngle(float angle) {
  // angle: -45 to +45 degrees
  // -45 = full left, 0 = center, +45 = full right
  angle = constrain(angle, -45, 45);
  int pwm = map(angle * 100, -4500, 4500, SERVO_MIN, SERVO_MAX);
  setPWM(SERVO_PIN, pwm);
  
  Serial.print("Steering: ");
  Serial.print(angle);
  Serial.println("°");
}

void centerSteering() {
  setPWM(SERVO_PIN, SERVO_CENTER);
  Serial.println("Steering centered");
}

// ===== BRUSHLESS MOTOR FUNCTIONS =====
void motorForward(int speed) {
  // speed: 1000-2000 (ESC range)
  speed = constrain(speed, ESC_MIN, ESC_MAX);
  setPWM(ESC_PIN, speed);
  Serial.print("Motor forward: ");
  Serial.println(speed);
}

void motorBackward(int speed) {
  // Most brushless ESCs don't support reverse
  // Instead: reduce throttle and steer + engage reverse logic if available
  // For now: stop and indicate reverse not available
  motorStop();
  Serial.println("Reverse not available for brushless motor");
}

void motorStop() {
  setPWM(ESC_PIN, ESC_MIN);
  Serial.println("Motor stopped");
}

// ===== COMPASS FUNCTIONS =====
void initCompass() {
  if (!compass.begin()) {
    Serial.println("HMC5883L not found!");
    while (1);
  }
  compass.setRange(HMC5883L_RANGE_1_3GA);
  compass.setMeasurementMode(HMC5883L_CONTINUOUS);
  Serial.println("Compass initialized");
}

float getHeading() {
  Vector raw = compass.readRaw();
  Vector norm = compass.readNormalized();
  float heading = atan2(norm.YAxis, norm.XAxis) * 180.0 / PI;
  
  // Correct for local magnetic declination (varies by location)
  // For Lagos, Nigeria: ~2.5° West (subtract from heading)
  heading -= 2.5;
  
  if (heading < 0) heading += 360;
  if (heading >= 360) heading -= 360;
  
  return heading;
}

// ===== GPS FUNCTIONS =====
void updateGPSData() {
  while (gpsSerial.available() > 0) {
    gps.encode(gpsSerial.read());
  }

  if (gps.location.isUpdated()) {
    robotState.latitude = gps.location.lat();
    robotState.longitude = gps.location.lng();
    robotState.isGPSLocked = true;

    String gpsJson = "{\"lat\":" + String(robotState.latitude, 6) + 
                     ",\"lng\":" + String(robotState.longitude, 6) + "}";
    client.publish(TOPIC_GPS, gpsJson.c_str());

    Serial.print("GPS: ");
    Serial.print(robotState.latitude, 6);
    Serial.print(", ");
    Serial.println(robotState.longitude, 6);
  }

  // Update heading from compass
  robotState.heading = getHeading();
}

// ===== NAVIGATION LOGIC =====
float calculateBearing(float lat1, float lon1, float lat2, float lon2) {
  float dLon = lon2 - lon1;
  float y = sin(dLon * PI / 180.0) * cos(lat2 * PI / 180.0);
  float x = cos(lat1 * PI / 180.0) * sin(lat2 * PI / 180.0) -
            sin(lat1 * PI / 180.0) * cos(lat2 * PI / 180.0) * cos(dLon * PI / 180.0);
  float bearing = atan2(y, x) * 180.0 / PI;
  return fmod(bearing + 360, 360);
}

float calculateDistance(float lat1, float lon1, float lat2, float lon2) {
  const float EARTH_RADIUS = 6371000; // meters
  float dLat = (lat2 - lat1) * PI / 180.0;
  float dLon = (lon2 - lon1) * PI / 180.0;
  float a = sin(dLat / 2) * sin(dLat / 2) +
            cos(lat1 * PI / 180.0) * cos(lat2 * PI / 180.0) *
            sin(dLon / 2) * sin(dLon / 2);
  float c = 2 * atan2(sqrt(a), sqrt(1 - a));
  return EARTH_RADIUS * c;
}

float normalizeAngle(float angle) {
  // Normalize angle to -180 to +180 range
  while (angle > 180) angle -= 360;
  while (angle < -180) angle += 360;
  return angle;
}

void navigateToWaypoint() {
  if (!robotState.isGPSLocked || !robotState.isNavigating) {
    return;
  }

  // Calculate distance to target
  robotState.distanceToTarget = calculateDistance(
    robotState.latitude, robotState.longitude,
    robotState.targetLat, robotState.targetLon
  );

  // Check if waypoint reached
  if (robotState.distanceToTarget < WAYPOINT_THRESHOLD) {
    motorStop();
    centerSteering();
    robotState.isNavigating = false;
    
    String msg = "{\"event\":\"waypoint_reached\",\"distance_m\":" + 
                 String(robotState.distanceToTarget, 1) + "}";
    client.publish(TOPIC_STATUS, msg.c_str());
    
    Serial.println("===== WAYPOINT REACHED =====");
    return;
  }

  // Calculate bearing to target
  robotState.bearingToTarget = calculateBearing(
    robotState.latitude, robotState.longitude,
    robotState.targetLat, robotState.targetLon
  );

  // Calculate steering error (difference between heading and target bearing)
  float bearingError = robotState.bearingToTarget - robotState.heading;
  bearingError = normalizeAngle(bearingError);

  Serial.print("[NAV] Dist:");
  Serial.print(robotState.distanceToTarget, 1);
  Serial.print("m | Bearing:");
  Serial.print(robotState.bearingToTarget, 1);
  Serial.print("° | Heading:");
  Serial.print(robotState.heading, 1);
  Serial.print("° | Error:");
  Serial.println(bearingError, 1);

  // Steering control with Ackermann geometry
  if (abs(bearingError) > TURN_DEADZONE) {
    // Calculate steering angle (proportional to bearing error)
    float steeringAngle = bearingError * (TURN_GAIN / 100.0);
    steeringAngle = constrain(steeringAngle, -45, 45);
    
    setSteeringAngle(steeringAngle);
    
    // Slow down during sharp turns
    int speed = MOTOR_SPEED;
    if (abs(steeringAngle) > 30) {
      speed = MOTOR_SPEED_SLOW;  // 30+ degrees: slow down
    }
    motorForward(speed);
  } else {
    // Aligned with target - go straight
    centerSteering();
    motorForward(MOTOR_SPEED);
    Serial.println("→ On course, moving forward");
  }

  lastDistance = robotState.distanceToTarget;
}

// ===== MQTT CALLBACK =====
void callback(char* topic, byte* payload, unsigned int length) {
  String cmd = "";
  for (int i = 0; i < length; i++) {
    cmd += (char)payload[i];
  }

  Serial.print("MQTT Command: ");
  Serial.println(cmd);

  // Handle mode switching
  if (cmd.startsWith("mode:")) {
    int colonIdx = cmd.indexOf(':');
    String newMode = cmd.substring(colonIdx + 1);
    
    if (newMode == "waypoint") {
      robotState.mode = "waypoint";
      Serial.println("Mode: WAYPOINT");
    } else if (newMode == "manual") {
      robotState.mode = "manual";
      robotState.isNavigating = false;
      motorStop();
      centerSteering();
      Serial.println("Mode: MANUAL");
    }
  }
  // Handle manual controls
  else if (cmd == "forward") {
    motorForward(MOTOR_SPEED);
    centerSteering();
  }
  else if (cmd == "backward") {
    motorBackward(MOTOR_SPEED);
  }
  else if (cmd == "left") {
    setSteeringAngle(-45);  // Full left turn
    motorForward(MOTOR_SPEED_SLOW);
  }
  else if (cmd == "right") {
    setSteeringAngle(45);   // Full right turn
    motorForward(MOTOR_SPEED_SLOW);
  }
  else if (cmd == "stop") {
    motorStop();
    centerSteering();
    robotState.isNavigating = false;
  }
  else if (cmd.startsWith("waypoint:")) {
    // Parse waypoint JSON
    int colonIdx = cmd.indexOf(':');
    String json = cmd.substring(colonIdx + 1);
    
    int latStart = json.indexOf("lat") + 5;
    int latEnd = json.indexOf(",", latStart);
    String latStr = json.substring(latStart, latEnd);
    float lat = latStr.toFloat();
    
    int lngStart = json.indexOf("lng") + 5;
    int lngEnd = json.indexOf("}", lngStart);
    String lngStr = json.substring(lngStart, lngEnd);
    float lng = lngStr.toFloat();
    
    if (lat != 0 && lng != 0) {
      robotState.targetLat = lat;
      robotState.targetLon = lng;
      robotState.isNavigating = true;
      robotState.mode = "waypoint";
      
      String response = "{\"mode\":\"waypoint\",\"targetLat\":" + 
                       String(robotState.targetLat, 6) + 
                       ",\"targetLon\":" + String(robotState.targetLon, 6) + "}";
      client.publish(TOPIC_STATUS, response.c_str());
      Serial.println("Navigating to waypoint...");
    }
  }
}

// ===== MQTT RECONNECT =====
void reconnectMQTT() {
  while (!client.connected()) {
    Serial.print("Connecting to MQTT... ");
    if (client.connect("roverClient")) {
      Serial.println("Connected!");
      client.subscribe(TOPIC_COMMAND);
      client.subscribe(TOPIC_WAYPOINT);
    } else {
      Serial.print("Failed. rc=");
      Serial.print(client.state());
      Serial.println(" Trying again in 3 seconds...");
      delay(3000);
    }
  }
}

// ===== WIFI RECONNECT =====
void reconnectWiFi() {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Reconnecting WiFi...");
    WiFi.begin(ssid, password);
    int attempts = 0;
    while (WiFi.status() != WL_CONNECTED && attempts < 20) {
      delay(500);
      Serial.print(".");
      attempts++;
    }
    if (WiFi.status() == WL_CONNECTED) {
      Serial.println("\nWiFi Reconnected!");
      Serial.print("IP: ");
      Serial.println(WiFi.localIP());
    }
  }
}

// ===== SETUP =====
void setup() {
  Serial.begin(115200);
  delay(1000);
  
  gpsSerial.begin(9600);
  
  // Initialize I2C for compass
  Wire.begin(D3, D4);  // SDA=D3, SCL=D4 (or adjust based on your pinout)
  delay(100);
  initCompass();
  
  // Set pin modes
  pinMode(ESC_PIN, OUTPUT);
  pinMode(SERVO_PIN, OUTPUT);
  
  // Initialize motor and servo to safe state
  motorStop();
  centerSteering();
  
  Serial.println("\n\n===== GPS ACKERMANN ROVER =====");
  Serial.println("Connecting WiFi...");
  
  WiFi.begin(ssid, password);
  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED && attempts < 20) {
    delay(300);
    Serial.print(".");
    attempts++;
  }
  
  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("\nWiFi Connected!");
    Serial.print("IP: ");
    Serial.println(WiFi.localIP());
  }
  
  client.setServer(mqtt_server, 1883);
  client.setCallback(callback);
  
  Serial.println("Waiting for GPS lock and compass calibration...");
  Serial.println("Hold robot level and rotate 360° for compass calibration");
}

// ===== LOOP =====
void loop() {
  reconnectWiFi();
  
  if (!client.connected()) {
    reconnectMQTT();
  }
  
  client.loop();
  updateGPSData();
  
  // Navigation loop
  if (robotState.isNavigating && robotState.isGPSLocked) {
    navigateToWaypoint();
  }
  
  delay(100); // 10 Hz update rate
}