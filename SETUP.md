# Slip bot + phone app: setup (about 40 minutes, all free)

How it works: you save a slip PDF into the Drive folder. Within about 5-10 minutes the bot reads it,
renames the file in Drive (MF-23.11.2026-ORD-67.pdf), saves it for the app, and sends a push
notification to every staff phone that turned notifications on. Staff tap the notification, then
Share to WhatsApp. Slips the bot cannot read are listed under "Needs a look" and also trigger a notification.

## 1. Firebase (free Spark plan)
1. Firebase console > Build > Firestore Database > Create database > Mumbai (asia-south1) > production mode.
2. Build > Authentication > Get started > Sign-in method > Google > Enable.
3. Project settings > General > Your apps > Web (</>) > register. Paste the config into `public/firebase-config.js`.
4. Project settings > Cloud Messaging > Web Push certificates > Generate key pair. Paste that key into
   `window.VAPID_KEY` in `public/firebase-config.js`.
   (If "Firebase Cloud Messaging API (V1)" shows as disabled on that page, enable it.)
5. Edit `firestore.rules`: put your email and each staff Gmail in the list.
6. On your computer: `npm install -g firebase-tools`, `firebase login`, `firebase use --add`,
   then `firebase deploy --only hosting,firestore:rules`.

## 2. Google key for the bot
1. Firebase console > Project settings > Service accounts > Generate new private key. Keep the file private.
2. Google Cloud console (same project) > APIs & Services > Library > enable "Google Drive API".
3. Open the key file, copy the `client_email` value. In Drive, share the Delivery Slips folder with that
   email as **Editor** (the bot must rename files). Set the folder's general access to Restricted.
   Staff who save slips into the folder also need Editor.
   (If key creation is blocked by an organisation policy, tell me and I will give the alternative.)

## 3. GitHub (runs the bot)
1. Create a new repository and upload this whole folder. Use a **public** repository: it holds no secrets,
   and public repositories get unlimited free run time. (A private one only has 2,000 free minutes a month,
   which a 5-minute schedule would use up; for private, change the cron to `*/30`.)
2. Settings > Secrets and variables > Actions > New repository secret. Add two:
   - GOOGLE_SERVICE_ACCOUNT_JSON : the full contents of the key file
   - DRIVE_FOLDER_ID : 1506-9bWdIM_iz4El_rW5HfUfs9fkCyZP
3. Actions tab > slipbot > Run workflow. A green tick means it can reach Drive and Firestore.

## 4. Staff phones
1. Open https://YOUR-PROJECT.web.app in Chrome > menu > Add to Home screen > open it > sign in with Google.
2. Tap **Turn on notifications** and allow. Do this once on each phone.
3. **iPhone:** notifications only work for an app added to the Home screen (iOS 16.4 or newer): Safari > Share >
   Add to Home Screen, then open it from the Home screen.
4. Save your sample slip into the Drive folder. Within a few minutes: the file is renamed in Drive, the phone
   gets a notification, and the card is in the app.

## Things to know
- A phone shows the notification only when the app is not open on screen; if it is open, the list just updates.
- Signing out in the app stops notifications on that phone. A phone that was uninstalled is cleaned up automatically.
- Only files changed in the last 72 hours are looked at (set MAX_AGE_HOURS to change), so old files are never touched.
- A bot run that hits a problem shows a red cross and GitHub emails the repository owner.
- GitHub pauses scheduled runs if the repository has no activity for 60 days. If slips stop arriving,
  open the Actions tab and press Enable. A tiny edit to README.md also resets the clock.
- Two copies of the same order: the first is kept, the second is listed under "Needs a look".
- Tests: `pip install -r requirements-dev.txt && playwright install chromium && sh tests/run_all.sh`
