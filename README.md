# Nexwork Tech: Invoice to TallyPrime

Upload a supplier bill (JPG, PNG, PDF), Gemini extracts seller, GST and totals, you review, and the Purchase Voucher is posted to TallyPrime.

## Run locally
```bash
pip install -r requirements.txt
cp .env.example .env        # then fill GEMINI_API_KEY (and MONGODB_URI if you want Atlas)
python -m streamlit run app.py
```

## Deploy on Render (recommended)
1. Push this folder to GitHub (`.env` is git-ignored, never commit it).
2. Render > New > Web Service > pick the repo. `render.yaml` is picked up automatically.
3. Add environment variables: `GEMINI_API_KEY`, `MONGODB_URI`.
4. MongoDB Atlas > Network Access: allow `0.0.0.0/0` (Render free tier has no fixed IP).

Vercel is not suitable: Streamlit needs a long-running server with websockets, Vercel only runs short serverless functions.

## Important: TallyPrime and the cloud
Tally's server (`localhost:9000`) lives on your own PC. A Render server cannot reach it.
- On the cloud: extraction, review, history (MongoDB) work. For Tally, use the "Download Tally XML" buttons and import in Tally.
- Direct "Post voucher" works when the app runs on the same PC/network as Tally (set `TALLY_URL`).
