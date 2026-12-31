# GIG INDIA Python API

This is a FastAPI implementation of the existing Node API. It ports
account and password flows, profiles, gigs and proposals, private gig and
student chats, moderation, reviews, admin tools, Cloudinary uploads, Twilio
notifications, Razorpay orders/payouts/refunds and the insights feeds. It uses
the existing /api paths, MongoDB collection names and document fields, JWT
format, and Socket.IO path/events. The React/Vite stack stays unchanged in
the frontend. No AI or LLM features are included.

## Local run

1. Use Python 3.10 or newer. Copy .env.example to .env and fill the same backend
   values used by the current service.
2. Install dependencies with pip install -r requirements.txt.
3. Start the ASGI app with uvicorn main:socket_app --host 0.0.0.0 --port 5000.

Run mocked API flow checks with `python -m unittest discover -s tests`.

The API root returns a small status JSON document. FastAPI's interactive docs
are disabled so the production service does not expose an unnecessary API
browser.

## Render configuration

Create a new Python web service pointed at this repository with Root Directory
backend-python, Build Command pip install -r requirements.txt, and Start
Command uvicorn main:socket_app --host 0.0.0.0 --port $PORT.

Use the existing MongoDB database and the same secrets as the Node service.
The two backends read and write the same collections, so the existing users,
gigs, proposals, chats, reviews and payments remain visible. Keep the Node
service running while deploying this new service. For cutover, update only the
Vercel environment values after the Python service is ready:

- VITE_API_URL=https://<python-render-host>/api
- VITE_SOCKET_URL=https://<python-render-host>

Then redeploy the unchanged frontend to use the Python API. Keep the Node
service available as rollback until the Python service is checked with
the live frontend.

## Data compatibility and safety

The Python API uses the existing MongoDB collections directly. It does not
create a second database or migrate records. Password hashes remain bcrypt
compatible with the current Node backend. The Node service should remain the
rollback target until the Python service has been deployed and its full
feature parity is confirmed.

Brevo sending still requires an active Brevo account. The user's Brevo
workspace was closed for sending, so password-reset, support and proposal email
delivery will still fail until an email provider is active and configured.
Changing backend language does not restore a suspended provider account.
