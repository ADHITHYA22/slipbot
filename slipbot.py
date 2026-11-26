"""Slip bot: watches one Drive folder, reads each delivery slip PDF, renames it in Drive,
saves it for the phone app (Firestore) and sends a push notification to the staff phones.

Run once per call (GitHub Actions calls it every 5 minutes):  python slipbot.py

State lives in Drive + Firestore, so the bot itself is stateless:
  * a file already named like MF-23.11.2026-ORD-67.pdf is finished and skipped
  * a file the bot could not read is tagged in Drive with its content hash, and skipped
    until someone replaces it with a different file
  * a slip saved but not yet announced by push notification is retried on the next run
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from slip_reader import OcrUnavailable, SlipParseError, read_slip, slip_filename

DONE_RE = re.compile(r"^[A-Za-z0-9]+-\d{2}\.\d{2}\.\d{4}-ORD-\d+\.pdf$")
MAX_PDF = 800 * 1024          # Firestore documents are limited to 1 MB
READER_VERSION = "3"          # raise this after improving the reader: files it rejected earlier get retried once


# ----------------------------------------------------------------------------- core
def process_file(f, drive, store, notifier, log):
    """Returns nothing. Raises only for unexpected (retryable) errors."""
    try:
        data = drive.download(f["id"])
        if not data.startswith(b"%PDF"):
            raise SlipParseError("Not a valid PDF")
        if len(data) > MAX_PDF:
            raise SlipParseError("PDF is too large (over 800 KB)")
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            tmp.write(data)
            tmp.flush()
            try:
                slip = read_slip(tmp.name)
            except (SlipParseError, OcrUnavailable):
                raise
            except Exception:                # damaged / password-protected PDF
                raise SlipParseError("Could not read this PDF")
        order = slip.order_no
        existing = store.get(order)
        if existing and existing.get("drive_id") != f["id"]:
            raise SlipParseError(f"{order} already imported")
        name = slip_filename(slip)
        if not existing:
            store.create(order, {
                "order": order, "customer": slip.customer, "date": slip.date,
                "qty": slip.total_quantity, "transport": slip.transport, "file": name,
                "products": ", ".join(f"{p.model} x{p.quantity}" for p in slip.products),
                "remarks": " | ".join(x for x in (slip.special_remarks, slip.customer_remark,
                                                  slip.transport_remark) if x),
                "drive_id": f["id"], "notified": not notifier.enabled,
            }, data)
        drive.rename(f["id"], name, {"slipbot": "done"})
        if hasattr(store, "clear_review"):
            store.clear_review(f["id"])      # remove an old "Needs a look" card for this file
        log(f"OK      {f['name']} -> {name}")
    except SlipParseError as e:
        store.add_review(f["id"], {"name": f["name"], "error": str(e)})
        drive.set_props(f["id"], {"slipbot_md5": f.get("md5") or "x", "slipbot_ver": READER_VERSION})
        notifier.text(f"{f['name']}: {e}")
        log(f"REVIEW  {f['name']}: {e}")


def run(drive, store, notifier, now=None, max_age_hours=72, log=print):
    now = now or datetime.now(timezone.utc)
    oldest = now - timedelta(hours=max_age_hours)
    errors = 0
    for f in drive.list():
        if DONE_RE.match(f["name"]):
            continue
        props = f.get("props", {})
        if props.get("slipbot_md5") == (f.get("md5") or "x") and props.get("slipbot_ver") == READER_VERSION:
            continue
        if f["modified"] < oldest:
            continue
        try:
            process_file(f, drive, store, notifier, log)
        except Exception as e:           # unexpected: leave untouched, retry next run
            errors += 1
            log(f"ERROR   {f['name']}: {e!r}")
    if notifier.enabled:
        for order, doc in store.unnotified():
            try:
                if notifier.send(doc):
                    store.mark_notified(order)
                    log(f"SENT    {order}")
                else:
                    errors += 1
                    log(f"ERROR   push failed for {order}")
            except Exception as e:
                errors += 1
                log(f"ERROR   push {order}: {e!r}")
    return errors


# ------------------------------------------------------------------------ real services
def _parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class GoogleDrive:
    def __init__(self, creds, folder_id):
        from googleapiclient.discovery import build
        self.svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.folder = folder_id

    def list(self):
        q = (f"'{self.folder}' in parents and trashed=false "
             "and (mimeType='application/pdf' or name contains '.pdf')")
        r = self.svc.files().list(
            q=q, pageSize=100, orderBy="modifiedTime desc",
            supportsAllDrives=True, includeItemsFromAllDrives=True,
            fields="files(id,name,modifiedTime,md5Checksum,appProperties)").execute()
        return [{"id": x["id"], "name": x["name"], "modified": _parse_time(x["modifiedTime"]),
                 "md5": x.get("md5Checksum"), "props": x.get("appProperties", {})}
                for x in r.get("files", [])]

    def download(self, fid):
        from googleapiclient.http import MediaIoBaseDownload
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, self.svc.files().get_media(fileId=fid, supportsAllDrives=True))
        done = False
        while not done:
            _, done = dl.next_chunk()
        return buf.getvalue()

    def rename(self, fid, name, props):
        self.svc.files().update(fileId=fid, body={"name": name, "appProperties": props},
                                supportsAllDrives=True, fields="id").execute()

    def set_props(self, fid, props):
        self.svc.files().update(fileId=fid, body={"appProperties": props},
                                supportsAllDrives=True, fields="id").execute()


class FirestoreStore:
    """slips/{ORDER}: card data.  pdfs/{ORDER}: the PDF bytes.  review/{driveId}: slips needing a look."""

    def __init__(self, creds, project):
        from google.cloud import firestore
        self.fs = firestore
        self.db = firestore.Client(project=project, credentials=creds)

    def get(self, order):
        d = self.db.collection("slips").document(order).get()
        return d.to_dict() if d.exists else None

    def create(self, order, doc, pdf):
        self.db.collection("pdfs").document(order).set({"data": pdf})      # PDF first, card second
        self.db.collection("slips").document(order).create({**doc, "created": self.fs.SERVER_TIMESTAMP})

    def unnotified(self):
        q = self.db.collection("slips").where("notified", "==", False).limit(20)
        return [(d.id, d.to_dict()) for d in q.stream()]

    def mark_notified(self, order):
        self.db.collection("slips").document(order).update({"notified": True})

    def devices(self):
        return [d.id for d in self.db.collection("devices").stream()]

    def drop_device(self, token):
        self.db.collection("devices").document(token).delete()

    def clear_review(self, drive_id):
        self.db.collection("review").document(drive_id).delete()

    def add_review(self, drive_id, doc):
        self.db.collection("review").document(drive_id).set({**doc, "at": self.fs.SERVER_TIMESTAMP})


class Push:
    """Firebase Cloud Messaging (free). Sends to every phone that turned notifications on in the app."""
    URL = "https://fcm.googleapis.com/v1/projects/{p}/messages:send"

    def __init__(self, session, project, store):
        self.session, self.url, self.store = session, self.URL.format(p=project), store
        self.enabled = True

    def _post(self, token, title, body, order):
        r = self.session.post(self.url, timeout=30, json={"message": {
            "token": token,
            "data": {"title": title, "body": body, "order": order},
            "webpush": {"headers": {"Urgency": "high", "TTL": "86400"}},
        }})
        return r.status_code

    def broadcast(self, title, body, order=""):
        """True if at least one phone got it, or if there was nobody to tell. False means: try again later."""
        tokens = self.store.devices()
        delivered = retry = 0
        for t in tokens:
            try:
                code = self._post(t, title, body, order)
            except Exception:
                retry += 1
                continue
            if code == 200:
                delivered += 1
            elif code == 404:                 # phone uninstalled / revoked: forget it
                self.store.drop_device(t)
            else:
                retry += 1
        return delivered > 0 or retry == 0

    def send(self, doc):
        return self.broadcast(f"New slip {doc['order']}",
                              f"{doc['customer']} - {doc['products']} ({doc['qty']} pcs)", doc["order"])

    def text(self, msg):
        try:
            self.broadcast("Slip needs a look", msg)
        except Exception:
            pass


def main():
    from google.oauth2 import service_account
    info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/datastore",
                      "https://www.googleapis.com/auth/firebase.messaging"])
    project = os.environ.get("FIREBASE_PROJECT_ID") or info["project_id"]
    from google.auth.transport.requests import AuthorizedSession
    store = FirestoreStore(creds, project)
    errors = run(GoogleDrive(creds, os.environ["DRIVE_FOLDER_ID"]), store,
                 Push(AuthorizedSession(creds), project, store),
                 max_age_hours=int(os.environ.get("MAX_AGE_HOURS", "72")))
    sys.exit(1 if errors else 0)       # a failed run makes GitHub email you


if __name__ == "__main__":
    main()
