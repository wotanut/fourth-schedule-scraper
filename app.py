import json
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Annotated
from uuid import uuid4

import requests
import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from dateutil import parser
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from icalendar import Calendar, Event

# --- CONFIG ---
load_dotenv()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")
ICS_FILE = os.getenv("ICS_FILE", "schedule.ics")
TOKEN_FILE = "token.json"
API_URL = "https://api.fourth.com/api/myschedules/schedule"
HOURLY_RATE = 10.10

app = FastAPI()
security = HTTPBasic()


# --- SCRAPER LOGIC ---
def save_cookie(cookie_str: str):
    with open(TOKEN_FILE, "w") as f:
        json.dump({"cookie": cookie_str}, f)


def get_cookie():
    """
    Reads and returns the stored cookie string from TOKEN_FILE.
    Returns empty string if not found or error occurs.
    """
    if not os.path.exists(TOKEN_FILE):
        return ""
    try:
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)
            return data.get("cookie", "")
    except Exception:
        return ""


def format_date(d: date) -> str:
    return d.strftime("%Y/%m/%d")


def fetch_schedules(top: int = 100) -> dict[str, object]:

    start_date = date.today()
    end_date = start_date + timedelta(days=30)

    print(f"Fetching schedule from {start_date} to {end_date}...")

    params = {
        "$orderby": "StartDateTime asc",
        "$top": str(top),
        "fromDate": format_date(start_date),
        "toDate": format_date(end_date),
    }

    # ⚠️ IMPORTANT: Cookies expire quickly.
    # If this script fails with a JSON error, you need a fresh cookie.
    load_dotenv()
    cookies = {"l7auth_prod": get_cookie()}

    if cookies["l7auth_prod"] == "my cookie goes here":
        print("⚠️  WARNING: You haven't pasted a real cookie in the script yet.")
        print("   The request will likely fail or redirect to a login page.")

    resp = requests.get(API_URL, params=params, cookies=cookies, timeout=10)

    try:
        resp.raise_for_status()
        data = resp.json()
    except requests.exceptions.HTTPError as e:
        print(f"HTTP Error: {e}")
        return {}
    except requests.exceptions.JSONDecodeError:
        print("Error: content was not JSON. Your cookie has likely expired.")
        return {}

    if not data or "entities" not in data:
        print("No data received.")
        return {}

    # --- PROCESS & MERGE ---
    # We pass the raw entities to our helper function
    final_shifts = merge_daily_shifts(data.get("entities", []))

    # --- GENERATE ICAL ---
    cal = Calendar()
    cal.add("prodid", "-//Fourth Schedule Export//")
    cal.add("version", "2.0")

    for item in final_shifts:
        props: dict = item.get("properties", {})  # type: ignore

        start_dt = parser.isoparse(props.get("startDateTime"))
        end_dt = parser.isoparse(props.get("endDateTime"))

        # Calculate Duration
        duration_hours = (end_dt - start_dt).total_seconds() / 3600

        # Calculate Pay (Custom Logic)
        pay_hours = duration_hours
        deduction_msg = ""

        # If shift is long, deduct break from pay estimate
        if duration_hours > BREAK_THRESHOLD:
            pay_hours -= UNPAID_BREAK_HOURS
            deduction_msg = f" (-{UNPAID_BREAK_HOURS}hr unpaid)"

        predicted_pay = pay_hours * HOURLY_RATE

        # Create Event
        event = Event()
        event.add("uid", str(uuid4()))
        event.add(
            "summary",
            f"{props.get('roleName', 'Shift')} @ {props.get('locationName', 'Work')}",
        )
        event.add("dtstart", start_dt)
        event.add("dtend", end_dt)

        description = (
            f"Role: {props.get('roleName', 'Unknown')}\n"
            f"Location: {props.get('locationName', 'Unknown')}\n"
            f"Hours: {duration_hours:.2f}\n"
            f"Est. Pay: £{predicted_pay:0.2f} (@ £{HOURLY_RATE:0.2f}/hr{deduction_msg})"
        )
        event.add("description", description)

        cal.add_component(event)

    # --- SAVE FILE ---
    output_file = "schedule.ics"
    with open(output_file, "wb") as f:
        f.write(cal.to_ical())

    print(f"✅ Success! iCal file written to {output_file}")


def merge_daily_shifts(entities):
    """
    Groups shifts by day, sorts them, and merges them if the gap
    between the previous end and current start is < 1 hour.
    """
    shifts_by_day = defaultdict(list)

    # 1. Group raw entities by Date
    for item in entities:
        props = item.get("properties", {})
        # Filter for Shifts only
        if str(props.get("scheduleItemType")) != "Shift":
            continue

        start_dt = parser.isoparse(props.get("startDateTime"))
        # Store tuple of (start_time, item_dict) so we can sort
        shifts_by_day[start_dt.date()].append(item)

    merged_results = []

    # 2. Process each day
    for day, items in shifts_by_day.items():
        # Sort by start time to ensure chronological order
        items.sort(key=lambda x: parser.isoparse(x["properties"]["startDateTime"]))

        daily_merged = []
        for current_item in items:
            if not daily_merged:
                daily_merged.append(current_item)
                continue

            last_item = daily_merged[-1]

            # Parse times
            last_end = parser.isoparse(last_item["properties"]["endDateTime"])
            curr_start = parser.isoparse(current_item["properties"]["startDateTime"])
            curr_end = parser.isoparse(current_item["properties"]["endDateTime"])

            # Calculate gap in hours
            gap_hours = (curr_start - last_end).total_seconds() / 3600

            if gap_hours < 1.0:
                # MERGE: Extend the 'last' shift to cover the 'current' shift
                # We update the actual JSON dictionary so the change persists
                new_end = max(last_end, curr_end)
                last_item["properties"]["endDateTime"] = new_end.isoformat()
                # (Optional) You could also concatenate role names here if they differ
            else:
                # Gap is too big (split shift), treat as separate event
                daily_merged.append(current_item)

        merged_results.extend(daily_merged)

    return merged_results


scheduler = BackgroundScheduler()
scheduler.add_job(fetch_schedules, "interval", hours=6)
scheduler.start()

# --- WEB ROUTES ---


def check_auth(credentials: Annotated[HTTPBasicCredentials, Depends(security)]):
    if credentials.username != ADMIN_USERNAME or credentials.password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Basic"})
    return credentials.username


@app.get("/schedule.ics")
def serve_calendar():
    if not os.path.exists(ICS_FILE):
        return "No schedule generated yet. Visit /admin to set cookie."
    return FileResponse(
        ICS_FILE, media_type="text/calendar", filename="work_schedule.ics"
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_page(username: str = Depends(check_auth)):
    current_cookie = get_cookie()
    return f"""
    <html>
        <head><title>Update Token</title></head>
        <body style="font-family: sans-serif; padding: 2rem;">
            <h2>Update Fourth Cookie</h2>
            <p>Current cookie starts with: <b>{current_cookie[:10]}...</b></p>
            <form action="/update" method="post">
                <textarea name="cookie" rows="5" cols="50" placeholder="Paste full l7auth_prod value here..."></textarea><br><br>
                <button type="submit" style="padding: 10px 20px; font-size: 16px; cursor: pointer;">Update & Run Scraper</button>
            </form>
        </body>
    </html>
    """


@app.post("/update")
def update_token(cookie: str = Form(...), username: str = Depends(check_auth)):
    clean_cookie = cookie.strip().strip(
        '"'
    )  # Remove quotes if user accidentally pasted them
    save_cookie(clean_cookie)
    fetch_schedules()  # Run immediately so user sees result
    return "✅ Cookie updated and scraper ran! You can close this window."


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
