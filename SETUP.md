# AMUP KG Fee Manager — Cloud backend staging v1

This is a **staging-only** backend for Google Cloud project `amup-kg-fee-manager`, intended for Cloud Run in `asia-south1` and the existing default Firestore database. It adds a read-only readiness check, a separate staff sign-in portal, server-side sessions, password hashing, and Super Admin-controlled teacher/officer account creation. It does **not** connect the original fee screens or synchronize or migrate student/payment records. Do not use real student or financial data yet. The existing GitHub Pages `index.html` is not included or replaced.

## Before deployment

1. Keep Cloud Run **Require authentication** (IAM) and the Firestore client rules **Restrictive**. Do not make this pilot public. The service has its own app sign-in in addition to IAM; a school staff account does not itself grant Cloud Run IAM access. The test portal is on the Cloud Run service URL, not GitHub Pages.
2. Create a dedicated runtime service account `amup-runtime` in the project. Give it Cloud Datastore User (`roles/datastore.user`) for Firestore data access. Set it as the Cloud Run service identity under the Security configuration. Grant the deployment principal Service Account User on that runtime identity if needed. Do not give the runtime identity Owner, Editor or Cloud Run Admin. Existing build identities are separate. Keep service-account keys out of GitHub; the client uses Application Default Credentials.
3. Review billing and set a budget alert before building. Cloud Run, Cloud Build, Artifact Registry and Firestore may incur charges. A budget alert is not a spending cap. Keep min instances 0 and max instances 2 for initial tests.
4. Extract this ZIP. Upload the individual files to the repository root, not the ZIP itself, in one commit. Prefer a separate development branch for review; only merge to main when you are ready to start the automatic build. Your existing Cloud Build trigger matches `^main$`, with Dockerfile `/Dockerfile`. Do not overwrite `index.html`. If your trigger is enabled, pushing to main automatically starts a build and deployment.
5. Open Cloud Build History and inspect the NEW build. If no new build starts, run the existing trigger against branch main, not Retry on the old failing commit. Verify Build, Push and Deploy all succeed. IAM errors must be diagnosed separately; do not broaden privileges indiscriminately.

## Verify the private service

In Cloud Shell using an account with Cloud Run Invoker permission:

```sh
URL=$(gcloud run services describe amup-kg-fee-manager --project=amup-kg-fee-manager --region=asia-south1 --format='value(status.url)')
curl -fsS -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/healthz"
curl -fsS -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/readyz"
```

The first endpoint checks process health only. The second checks Firestore read access, returning `firestore_read_access: true` on success. It does not establish write access or full data synchronization.

## Bootstrap a fictional Super Admin (after verification)

From an authorized development machine/Cloud Shell, use the repository source containing these files. Use an authenticated Google account with Firestore write access. Ensure Application Default Credentials are configured for that account. Do not paste passwords into a shell command, GitHub or chat.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python bootstrap_admin.py
```

Enter a test username and password when prompted. The script creates only a staging account and refuses to overwrite an existing username. The portal requires an HTTPS path and Cloud Run IAM access; use an authorized HTTPS test route for browser tests. Do not open public access to work around IAM. `/api/login`, `/api/me`, `/api/logout`, `/api/staff` are staging endpoints. Session expiry is enforced; retention cleanup, password reset/change, account recovery, account disable UI, stronger abuse controls, audit logs and complete security review are pending. Use fictitious test data only.

## Local checks already performed

Python compilation, password hash/verify, username normalization, division-permission helper, process health, portal response, anonymous API denial and cross-origin rejection passed. Docker build, real Firestore operations, actual Cloud Run deployment, browser sign-in and multi-device integration have not been tested here.
