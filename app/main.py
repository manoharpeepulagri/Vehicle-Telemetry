from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Form, Response, Depends, HTTPException, status, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi import Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.concurrency import run_in_threadpool
from fastapi_mqtt import FastMQTT, MQTTConfig
import json
import uvicorn
from pathlib import Path
from collections import defaultdict, deque
import csv
import os
import math
from datetime import datetime, timedelta
from typing import Optional
import pytz  # <--- NEW IMPORT

app = FastAPI()

# --- CONFIGURATION ---
ADMIN_USER = "Sedyam"
ADMIN_PASS = "Plough789"
SESSION_COOKIE = "vehicle_fleet_session"

# --- TIMEZONE FIX ---
# Define IST Timezone
IST = pytz.timezone('Asia/Kolkata')

def get_ist_now():
    """Returns current time in IST"""
    return datetime.now(IST)

# --- 1. CORS Middleware ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# --- Logging Setup ---
LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

# Throttling tracker for stress logs
stress_log_tracker = defaultdict(lambda: datetime.min.replace(tzinfo=IST))

# Last known good values for every vehicle (Fill-Forward Memory)
vehicle_state_memory = defaultdict(dict)

def cleanup_old_logs():
    """Deletes logs that do not match today's date (in IST)."""
    try:
        today_str = get_ist_now().strftime("%Y-%m-%d")
        for filename in os.listdir(LOG_DIR):
            if filename.endswith(".csv") and "stress_events" not in filename:
                if not filename.startswith(today_str):
                    try:
                        os.remove(os.path.join(LOG_DIR, filename))
                    except: pass
    except Exception as e:
        print(f"Cleanup Error: {e}")

def save_to_csv(vehicle_id, data):
    """Saves telemetry data with Fill-Forward (Sample & Hold) logic."""
    try:
        cleanup_old_logs()

        # FIXED: Use IST date for filename
        today = get_ist_now().strftime("%Y-%m-%d")
        filename = f"{LOG_DIR}/{today}_{vehicle_id}.csv"
        file_exists = os.path.isfile(filename)

        gnss = data.get('gnss', {}) or {}
        signals = data.get('signals', {}) or {}
        timestamp_unix = data.get('timestamp')
        
        # FIXED: Handle Timestamp to be IST
        try:
            if timestamp_unix:
                # If timestamp is from device (epoch), convert to IST
                ts_dt = datetime.fromtimestamp(timestamp_unix / 1000 if timestamp_unix > 1e10 else timestamp_unix, IST)
            else:
                # Use server time in IST
                ts_dt = get_ist_now()
            
            timestamp_str = ts_dt.strftime("%H:%M:%S")
        except:
            timestamp_str = get_ist_now().strftime("%H:%M:%S")

        # --- FILL FORWARD LOGIC ---
        mem = vehicle_state_memory[vehicle_id]

        def get_val(keys, state_key):
            val = None
            if isinstance(keys, list):
                for k in keys:
                    if signals.get(k) is not None:
                        val = signals.get(k)
                        break
            else:
                val = signals.get(keys)
            
            if val is not None:
                mem[state_key] = val
                return val
            return mem.get(state_key)

        row = {
            "timestamp": timestamp_str,
            "lat": gnss.get('lat'), 
            "lon": gnss.get('lon'),
            "altitude": gnss.get('alt'),
            "satellites": gnss.get('sats'),
            "hdop": gnss.get('hdop'),
            "fix_type": gnss.get('fix'),
            "vehicle_direction_deg": data.get('vehicle_direction_deg', 0),
            
            "speed_kmh": get_val('Speed', 'speed'),
            "soc_percent": get_val(['ActualSOCPercentage', 'RSOC', 'SOC'], 'soc'),
            "battery_voltage_v": get_val('BatteryVoltage', 'bat_volt'),
            "battery_current_a": get_val('Battery_current', 'bat_curr'),
            "battery_energy_wh": get_val('BatteryEnergy', 'bat_eng'),
            
            "motor_temp_c": get_val('Tr_Mtr_Temp', 'mtr_temp'),
            "motor_rpm": get_val(['Motor_Rpm', 'RPM'], 'mtr_rpm'),
            "motor_current_rms_a": get_val('Mtr_RMS_currents', 'mtr_curr'),
            
            "odometer_km": get_val('Main_Odometer', 'odo'),
            "spray_pump_status": get_val('Spray_Pump_Status', 'spray'),
            "field_mode": get_val('Field_Mode', 'field'),
            "travel_mode": get_val('Travel_Mode', 'travel'),
            
            "gear_low": get_val('Gear_Low', 'g_low'),
            "gear_high": get_val('Gear_High', 'g_high'),
            "drive_forward": get_val('Drive_Forward', 'd_fwd'),
            "drive_reverse": get_val('Drive_Reverse', 'd_rev'),
            
            "controller_temp_c": get_val('Ctrl_Temperature', 'ctrl_temp'),
            "controller_voltage_v": get_val('Ctrl_Bat_Voltage', 'ctrl_volt'),
            "controller_current_a": get_val('Ctrl_Bat_Current', 'ctrl_curr'),
            
            "hyd_motor_temp_c": get_val('hyd_Motor_temperature', 'hyd_m_temp'),
            "hyd_controller_temp_c": get_val('hyd_Controller_temperature', 'hyd_c_temp'),
            
            "dc_voltage_v": get_val('DC_voltage', 'dc_v'),
            "net_current_a": get_val('Current', 'net_curr'),
            
            "slaves": get_val('NoOfSlaves', 'slaves')
        }

        vehicle_state_memory[vehicle_id] = mem

        with open(filename, mode='a', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=row.keys())
            if not file_exists: writer.writeheader()
            writer.writerow(row)     
    except Exception as e:
        print(f"❌ CSV Error: {e}")

def check_stress_events(vehicle_id, data):
    """Logs stress events (throttled)."""
    try:
        signals = data.get('signals', {}) or {}
        motor_current = signals.get('Mtr_RMS_currents') or 0
        motor_temp = signals.get('Tr_Mtr_Temp') or 0
        
        if motor_current > 80 or motor_temp > 80:
            last_log = stress_log_tracker[vehicle_id]
            # FIXED: Compare timezone-aware datetimes
            if get_ist_now() - last_log < timedelta(seconds=60):
                return

            stress_log_tracker[vehicle_id] = get_ist_now()
            filename = f"{LOG_DIR}/stress_events.csv"
            file_exists = os.path.isfile(filename)
            row = {
                "date": get_ist_now().strftime("%Y-%m-%d"),
                "time": get_ist_now().strftime("%H:%M:%S"),
                "vehicle_id": vehicle_id,
                "reason": [],
                "value_current": motor_current,
                "value_temp": motor_temp
            }
            if motor_current > 80: row['reason'].append("High Current")
            if motor_temp > 80: row['reason'].append("Overheat")
            row['reason'] = " & ".join(row['reason'])

            with open(filename, mode='a', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=row.keys())
                if not file_exists: writer.writeheader()
                writer.writerow(row)
                print(f"⚠️  STRESS EVENT [{vehicle_id}]: {row['reason']}")
    except: pass

def calculate_distances(points):
    """Calculates total distance AND spray distance."""
    total_km = 0.0
    spray_km = 0.0
    R = 6371  # Earth radius km
    for i in range(len(points) - 1):
        lat1, lon1 = points[i][0], points[i][1]
        lat2, lon2 = points[i+1][0], points[i+1][1]
        spray_status = points[i][2]
        
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = (math.sin(dlat / 2)**2 +
             math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
             math.sin(dlon / 2)**2)
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        distance = R * c
        
        if distance > 0.0005:
            total_km += distance
            if int(float(spray_status)) == 1:
                spray_km += distance
    return round(total_km, 3), round(spray_km, 3)

# --- WebSocket Manager ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: dict[str, list[WebSocket]] = defaultdict(list)
        self.vehicle_data: dict[str, dict] = {} 

    async def connect(self, websocket: WebSocket, vehicle_id: str):
        await websocket.accept()
        self.active_connections[vehicle_id].append(websocket)
        print(f"✅ WebSocket connected for vehicle: {vehicle_id}")

    def disconnect(self, websocket: WebSocket, vehicle_id: str):
        if vehicle_id in self.active_connections:
            if websocket in self.active_connections[vehicle_id]:
                self.active_connections[vehicle_id].remove(websocket)

    async def broadcast_to_vehicle(self, data: dict, vehicle_id: str):
        if vehicle_id not in self.active_connections: return
        self.vehicle_data[vehicle_id] = data
        text = json.dumps(data)
        dead = []
        for ws in self.active_connections[vehicle_id]:
            try: await ws.send_text(text)
            except: dead.append(ws)
        for ws in dead: self.disconnect(ws, vehicle_id)

manager = ConnectionManager()

# --- MQTT Setup ---
mqtt_config = MQTTConfig(
    host="w8e06e1d.ala.asia-southeast1.emqxsl.com",
    port=8883,
    keepalive=60,
    username="PRUDHVI",
    password="PRUDHVI",
    ssl=True,
    client_id="CAN_LOGGER_SERVER_001",
)
mqtt = FastMQTT(config=mqtt_config)
mqtt.init_app(app)

@mqtt.on_connect()
def handle_connect(client, flags, rc, properties):
    print("✅ MQTT Connected")
    mqtt.client.subscribe("vehicle/+/data")

@mqtt.on_message()
async def handle_message(client, topic, payload, qos, properties):
    parts = topic.split('/')
    if len(parts) >= 2:
        vid = parts[1]
        data = json.loads(payload.decode())

        data["vehicle_id"] = vid
        data["timestamp"] = int(get_ist_now().timestamp() * 1000)

        await run_in_threadpool(save_to_csv, vid, data)
        await run_in_threadpool(check_stress_events, vid, data)
        await manager.broadcast_to_vehicle(data, vid)


# ================================
# === AUTHENTICATION LOGIC ===
# ================================

def get_current_user(vehicle_fleet_session: Optional[str] = Cookie(None)):
    """Dependency to check if user is logged in via cookie"""
    if vehicle_fleet_session != "authenticated_admin":
        return None
    return vehicle_fleet_session

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Serve the login HTML page"""
    return templates.TemplateResponse("login.html", {"request": request})

@app.post("/login")
async def login(response: Response, request: Request, username: str = Form(...), password: str = Form(...)):
    """Handle login form submission"""
    if username == ADMIN_USER and password == ADMIN_PASS:
        # Create redirect to dashboard
        response = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
        # Set a session cookie
        response.set_cookie(
            key=SESSION_COOKIE, 
            value="authenticated_admin", 
            httponly=True, 
            max_age=86400  # 24 hours
        )
        return response
    else:
        return templates.TemplateResponse("login.html", {"request": request, "error": "Invalid Credentials"})

@app.get("/logout")
async def logout(response: Response):
    """Logout and clear cookie"""
    response = RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key=SESSION_COOKIE)
    return response

# ================================
# === PROTECTED APP ENDPOINTS ===
# ================================

@app.get("/", response_class=HTMLResponse)
async def index(request: Request, user: Optional[str] = Depends(get_current_user)):
    """Protected Dashboard"""
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    
    # Create the response object
    response = templates.TemplateResponse("index.html", {"request": request})
    
    # Force the browser to NOT cache the page
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    
    return response

@app.websocket("/ws/vehicle/{vehicle_id}")
async def vehicle_ws(websocket: WebSocket, vehicle_id: str):
    """Protected WebSocket"""
    # Check for authentication cookie in the websocket handshake
    cookie = websocket.cookies.get(SESSION_COOKIE)
    
    if cookie != "authenticated_admin":
        print(f"❌ Unauthenticated WebSocket attempt for {vehicle_id}")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect(websocket, vehicle_id)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket, vehicle_id)
    except Exception as e:
        print(f"❌ WebSocket Error: {e}")
        manager.disconnect(websocket, vehicle_id)

@app.get("/history/{vehicle_id}")
async def get_history(vehicle_id: str, user: Optional[str] = Depends(get_current_user)):
    """Protected History Endpoint"""
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    # FIXED: Look for file using IST date
    today = get_ist_now().strftime("%Y-%m-%d")
    filename = f"{LOG_DIR}/{today}_{vehicle_id}.csv"
    path = []
    last_state = None
    
    if os.path.exists(filename):
        try:
            with open(filename, mode='r') as f:
                reader = csv.DictReader(f)
                rows = list(reader)
                for row in rows:
                    if row.get('lat') and row.get('lon'):
                        try:
                            lat = float(row['lat'])
                            lon = float(row['lon'])
                            spray = float(row.get('spray_pump_status', 0))
                            field_mode = float(row.get('field_mode', 0))
                            path.append([lat, lon, spray, field_mode])
                        except: continue
                if rows:
                    last_state = rows[-1]
        except Exception as e:
            print(f"❌ History read error: {e}")
    
    total_km, spray_km = calculate_distances(path)

    return JSONResponse(content={
        "path": path,
        "gps_distance_km": total_km,
        "spray_distance_km": spray_km,
        "last_state": last_state
    })

@app.get("/download/{vehicle_id}")
async def download_csv(vehicle_id: str, user: Optional[str] = Depends(get_current_user)):
    """Protected Download Endpoint"""
    if not user:
        raise HTTPException(status_code=401, detail="Unauthorized")
        
    # FIXED: Download file using IST date
    today = get_ist_now().strftime("%Y-%m-%d")
    filename = f"{LOG_DIR}/{today}_{vehicle_id}.csv"
    
    if os.path.exists(filename):
        return FileResponse(filename, filename=f"{today}_{vehicle_id}.csv")
    return JSONResponse({"error": "No data found"}, status_code=404)

if __name__ == "__main__":
    # IMPORTANT: Run with workers=1 to prevent memory fragmentation
    uvicorn.run("main:app", host="0.0.0.0", port=8000, workers=1)