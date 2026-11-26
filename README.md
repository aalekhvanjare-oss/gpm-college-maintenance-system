# GPM College Maintenance System

A Flask and MongoDB campus maintenance portal with requester accounts, an admin operations portal, equipment records, photo evidence, transparent request timelines, and AI-assisted category and priority triage.

## Features
- Requester registration and sign-in
- Admin sign-in and invite-protected admin registration
- Maintenance requests with private photo evidence
- AI-assisted category and priority suggestions (OpenAI API key optional; basic guidance is available without it)
- Staff assignment, status updates, expected dates, and public notes
- Time-stamped activity history visible to requesters

## Run locally
1. Start MongoDB.
2. Create a virtual environment and install dependencies: 
   
   
py -m venv .venv
   
   
.venv\Scripts\Activate.ps1
   
   
pip install -r requirements.txt
3. Copy .env.example to .env and configure the secret, MongoDB URI, and admin account.
4. Run python app.py and open http://127.0.0.1:5000.

Do not commit .env, local uploads, or real personal maintenance data. Use a separate demo database before sharing this project.
