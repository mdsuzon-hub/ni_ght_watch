# create a virtual environment and install dependencies
python3 -m venv .venv

# activate the virtual environment
source .venv/bin/activate

# install the required dependencies
pip install -r requirements.txt


# Start the server (one worker only)
uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1

# Run the tests (in a second terminal, same venv){
  "session_id": "S-POSTMAN-01",
  "seq": 8,
  "type": "TRANSFER",
  "ts": "2026-12-10T22:35:00+06:00",
  "received_at": "2026-12-10T22:35:01+06:00",
  "customer": {
    "id": "C-201", "segment": "SALARIED", "age_band": "26-35",
    "account_age_days": 900, "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"
  },
  "account_id": "A-201",
  "amount": 12000,
  "rail": "NPSB",
  "device_id": "D-99",
  "geo": "Dhaka",
  "counterparty": {
    "account_id": "X-882", "bank": "City Bank", "name": "Mule Account", "first_seen": null
  }
}
uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1