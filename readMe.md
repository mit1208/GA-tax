# 2026 Tax Estimator (Federal + Georgia)

Flask app. All 2026 tax values live in `CONFIG` at the top of `app.py`.
Estimates only, not tax advice.

## Run locally
    pip install -r requirements.txt
    python app.py

## Deploy
1. Push this folder to GitHub (files must be at the repo root).
2. vercel.com > Add New > Project > import the repo > Deploy.
   Vercel detects Flask from `app.py` automatically.
