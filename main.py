from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from onvif import ONVIFCamera
from wsdiscovery import WSDiscovery
import ffmpeg, cv2, time, pathlib

app = FastAPI(title="VisionGate Demo")
app.mount("/static", StaticFiles(directory="static"), name="static")

RECORD_DIR = pathlib.Path("recordings")
RECORD_DIR.mkdir(exist_ok=True)

CAMERAS = {}

# ----------------- Discovery -----------------
def discover():
    wsd = WSDiscovery(); wsd.start()
    services = wsd.searchServices()
    hosts = []
    for s in services:
        for x in s.getXAddrs():
            h = x.split("//")[-1].split("/")[0].split(":")[0]
            hosts.append(h)
    wsd.stop()
    return list(set(hosts))

# ----------------- Get RTSP ------------------
def get_rtsp(ip, user, pw):
    try:
        cam = ONVIFCamera(ip, 80, user, pw)
        media = cam.create_media_service()
        prof = media.GetProfiles()[0]
        req = media.create_type('GetStreamUri')
        req.StreamSetup={'Stream':'RTP-Unicast','Transport':{'Protocol':'RTSP'}}
        req.ProfileToken = prof.token
        uri = media.GetStreamUri(req)
        return uri.Uri
    except Exception as e:
        print("RTSP error:", e)
        return None

# ----------------- PTZ Move ------------------
def ptz_move(ip, user, pw, direction, speed=0.5):
    try:
        cam = ONVIFCamera(ip, 80, user, pw)
        ptz = cam.create_ptz_service()
        media = cam.create_media_service()
        profile = media.GetProfiles()[0]
        req = ptz.create_type('ContinuousMove')
        req.ProfileToken = profile.token
        req.Velocity = {"PanTilt": {}, "Zoom": {}}

        if direction=="up":    req.Velocity["PanTilt"].update({"x":0,"y":speed})
        if direction=="down":  req.Velocity["PanTilt"].update({"x":0,"y":-speed})
        if direction=="left":  req.Velocity["PanTilt"].update({"x":-speed,"y":0})
        if direction=="right": req.Velocity["PanTilt"].update({"x":speed,"y":0})
        if direction=="zoomin": req.Velocity["Zoom"].update({"x":speed})
        if direction=="zoomout": req.Velocity["Zoom"].update({"x":-speed})

        ptz.ContinuousMove(req)
        time.sleep(0.4)
        ptz.Stop({'ProfileToken': profile.token})
        return True
    except Exception as e:
        print("PTZ error:", e)
        return False

# ----------------- Routes --------------------
@app.get("/", response_class=HTMLResponse)
def home():
    return pathlib.Path("static/index.html").read_text(encoding="utf-8")


@app.get("/api/discover")
def api_discover(): return discover()

@app.post("/api/add/{cid}")
def api_add(cid: int, ip: str, user: str, pw: str):
    """
    Try to add a camera by ONVIF first.
    If ONVIF fails, attempt known RTSP URL patterns (OEM fallback).
    """
    import logging
    logging.basicConfig(level=logging.INFO)
    from onvif import ONVIFCamera, exceptions

    try:
        # Try ONVIF discovery
        cam = ONVIFCamera(ip, 80, user, pw)
        media_service = cam.create_media_service()
        profiles = media_service.GetProfiles()
        uri = media_service.GetStreamUri({'StreamSetup': {'Stream': 'RTP-Unicast',
                                                          'Transport': {'Protocol': 'RTSP'}},
                                          'ProfileToken': profiles[0].token})
        rtsp = uri.Uri
        logging.info(f"ONVIF stream found: {rtsp}")
    except exceptions.ONVIFError:
        # ONVIF failed — fallback logic based on OEM patterns
        logging.warning(f"ONVIF not available for {ip}, using RTSP fallback")
        rtsp = None

    if not rtsp:
        # Common OEM fallback patterns
        oem_patterns = [
            f"rtsp://{user}:{pw}@{ip}:554/Streaming/Channels/101",  # Hikvision
            f"rtsp://{user}:{pw}@{ip}/live/ch00_0",                  # Dahua
            f"rtsp://{user}:{pw}@{ip}:554/live",                     # CP Plus / generic
            f"rtsp://{user}:{pw}@{ip}:554/stream1",                  # Uniview / OEMs
        ]

        # Try each pattern with ffmpeg to validate quickly
        import subprocess
        for url in oem_patterns:
            try:
                test = subprocess.run(
                    ["ffmpeg", "-rtsp_transport", "tcp", "-i", url, "-t", "2", "-f", "null", "-"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5
                )
                if test.returncode == 0:
                    rtsp = url
                    logging.info(f"RTSP stream verified: {url}")
                    break
            except Exception:
                continue

    if not rtsp:
        return {"ok": False, "error": "Unable to connect to camera via ONVIF or RTSP"}

    # Store the working camera
    CAMERAS[cid] = {"ip": ip, "user": user, "pass": pw, "rtsp": rtsp}
    return {"ok": True, "rtsp": rtsp}

@app.get("/stream/{cid}")
def stream(cid:int):
    if cid not in CAMERAS: raise HTTPException(404)
    rtsp=CAMERAS[cid]["rtsp"]
    cap=cv2.VideoCapture(rtsp)
    def gen():
        while True:
            ok,frame=cap.read()
            if not ok: break
            ok,j=cv2.imencode(".jpg",frame)
            yield(b"--frame\r\nContent-Type:image/jpeg\r\n\r\n"+j.tobytes()+b"\r\n")
    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

@app.post("/record/{cid}")
def record(cid:int, seconds:int=10):
    if cid not in CAMERAS: raise HTTPException(404)
    rtsp=CAMERAS[cid]["rtsp"]
    fname=RECORD_DIR/f"cam{cid}_{int(time.time())}.mp4"
    (ffmpeg.input(rtsp,t=seconds).output(str(fname),c="copy").run(quiet=True))
    return {"ok":True,"file":str(fname)}

@app.get("/export/{filename}")
def export(filename:str):
    f=RECORD_DIR/filename
    if not f.exists(): raise HTTPException(404)
    return FileResponse(str(f), filename=f.name)

@app.post("/api/ptz/{cid}")
def ptz_control(cid:int, direction:str):
    if cid not in CAMERAS: raise HTTPException(404,"Camera not found")
    cam=CAMERAS[cid]
    ok=ptz_move(cam["ip"],cam["user"],cam["pass"],direction)
    if not ok: raise HTTPException(400,"PTZ failed")
    return {"ok":True,"direction":direction}

@app.post("/api/add_rtsp/{cid}")
def api_add_rtsp(cid: int, rtsp: str):
    """
    Add camera directly by RTSP URL (no ONVIF lookup).
    Example:
      POST /api/add_rtsp/5?rtsp=rtsp://184.72.239.149/vod/mp4:BigBuckBunny_175k.mov
    """
    CAMERAS[cid] = {"ip": "", "user": "", "pass": "", "rtsp": rtsp}
    return {"ok": True, "rtsp": rtsp}

import json, os
from fastapi import Query

USERS_FILE = "users.txt"
LOG_FILE = "activity_logs.txt"

# create the files if they don't exist
if not os.path.exists(USERS_FILE):
    with open(USERS_FILE, "w") as f:
        f.write("admin,admin123,superadmin\n")  # default credentials

if not os.path.exists(LOG_FILE):
    with open(LOG_FILE, "w") as f:
        f.write("System initialized.\n")

@app.get("/api/admin_login")
def admin_login(u: str = Query(...), p: str = Query(...)):
    """Validate admin credentials stored in users.txt"""
    with open(USERS_FILE) as f:
        for line in f:
            user, pwd, role = line.strip().split(",")
            if u == user and p == pwd and role == "superadmin":
                with open(LOG_FILE) as lf:
                    logs = [line.strip() for line in lf.readlines()]
                return {"ok": True, "logs": logs}
    return {"ok": False}

@app.post("/api/create_user")
def create_user(u: str = Query(...), p: str = Query(...), r: str = Query(...)):
    """Create a new user entry in users.txt"""
    with open(USERS_FILE, "a") as f:
        f.write(f"{u},{p},{r}\n")

    with open(LOG_FILE, "a") as lf:
        lf.write(f"User '{u}' created with role '{r}'.\n")

    return {"ok": True}

