import re
import random
import requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

import openpyxl
from datetime import timedelta
from django.utils import timezone
from threading import Timer, Thread
from django.utils.dateparse import parse_datetime
from django.core.cache import cache
from django.db import transaction
from zoneinfo import ZoneInfo
from django.conf import settings

IST = ZoneInfo("Asia/Kolkata")

from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import MultiPartParser, JSONParser
from rest_framework.response import Response

from .models import (
    User,
    CallerID,
    VoiceMediaFile,
    VoiceCampaign,
    VoiceCampaignResponse,
    VoiceCallDisposition,
    CreditHistory,
)

# =====================================
# OBD API CONFIG
# =====================================
OBD_API_URL    = "https://154.210.187.101/OBDAPI/webresources/CreateOBDCampaignPost"
OBD_UKEY       = "rEfOPQTLgdO7uoa2Cl0WVZaeC"
OBD_SERVICE_NO = "8071943020"

# Campaign auto-completes (pending -> done) somewhere between 5-10 minutes
AUTO_COMPLETE_MIN_SECONDS = 300   # 5 min
AUTO_COMPLETE_MAX_SECONDS = 600   # 10 min


# =====================================
# CHATWAY WHATSAPP NOTIFY CONFIG
# =====================================
CHATWAY_USERNAME      = "APIDEMO"
CHATWAY_TOKEN         = "S1kzdnF3MkJnVFgyU0F6cXIvNE5wdz09"
CHATWAY_SEND_URL      = "https://int.chatway.in/api/send-msg"
ADMIN_WHATSAPP_NUMBER = "918381845350"


# =====================================
# SHARED HTTP SESSION — connection pooling / keep-alive
# reuses TCP+TLS connections across requests instead of a fresh
# handshake every single call. Noticeably faster on repeated
# OBD / Catbox / Chatway calls, especially on Render's network.
# =====================================
SESSION = requests.Session()
SESSION.headers.update({"Connection": "keep-alive"})


def send_whatsapp_notification(message, number=ADMIN_WHATSAPP_NUMBER):
    """Sends a WhatsApp text message via Chatway API. Never raises — logs and returns bool."""
    try:
        params = {
            "username": CHATWAY_USERNAME,
            "number"  : number,
            "message" : message,
            "token"   : CHATWAY_TOKEN,
        }
        resp = SESSION.get(CHATWAY_SEND_URL, params=params, timeout=15)
        print(f"WHATSAPP NOTIFY -> status={resp.status_code} body={resp.text}")
        return resp.status_code == 200
    except Exception as e:
        print("WHATSAPP NOTIFY ERROR:", e)
        return False


def notify_async(message, number=ADMIN_WHATSAPP_NUMBER):
    """
    Fire-and-forget WhatsApp notification. The API response to the
    user does NOT wait for this — it fires in a background thread so
    upload/approve endpoints return instantly instead of blocking on
    a slow-ish external WhatsApp API call.
    """
    Thread(target=send_whatsapp_notification, args=(message, number), daemon=True).start()


# =====================================
# CLEAN NUMBER
# =====================================
def clean_number(number):
    num = str(number).strip()

    # Keep digits only
    digits = "".join(filter(str.isdigit, num))

    if not digits:
        return None

    # +91 / 91XXXXXXXXXX -> XXXXXXXXXX
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]

    # Must be exactly 10 digits
    if len(digits) != 10:
        return None

    # Indian mobile number must start with 6, 7, 8 or 9
    if digits[0] not in ("6", "7", "8", "9"):
        return None

    return digits


# =====================================
# AUTO-COMPLETE CAMPAIGN (pending -> done)
# DB-driven: server restart hone par bhi kaam karega
# =====================================
def _delay_for(campaign_id):
    """Har campaign ka fixed 5-10 min delay (id se nikalta hai, restart-safe)."""
    span = AUTO_COMPLETE_MAX_SECONDS - AUTO_COMPLETE_MIN_SECONDS + 1
    return AUTO_COMPLETE_MIN_SECONDS + (campaign_id * 7919) % span



def finalize_campaign(campaign_id):
    try:
        with transaction.atomic():
            campaign = (
                VoiceCampaign.objects
                .select_for_update()
                .select_related("user")
                .get(id=campaign_id)
            )

            if campaign.status != "pending":
                return

            all_results = campaign.results or []

            real_call_numbers = [
                item["number"]
                for item in all_results
                if item.get("real_call") is True and item.get("number")
            ]

            not_called_numbers = [
                item["number"]
                for item in all_results
                if item.get("real_call") is False and item.get("number")
            ]

            # Existing report format
            simulated_results = build_simulated_results(real_call_numbers)

            not_called_results = [
                {
                    "number": number,
                    "status": "Not Called",
                    "real_call": False,
                    "simulated": False,
                }
                for number in not_called_numbers
            ]

            final_results = simulated_results + not_called_results

            answer_count = sum(
                1 for r in simulated_results if r["status"] == "Answer"
            )
            no_answer_count = sum(
                1 for r in simulated_results if r["status"] == "No Answer"
            )
            failed_count = sum(
                1 for r in simulated_results if r["status"] == "Failed"
            )
            invalid_count = sum(
                1 for r in simulated_results if r["status"] == "Invalid"
            )

            campaign.success = answer_count
            campaign.no_answer = no_answer_count
            campaign.failed = failed_count
            campaign.nonwa = invalid_count
            campaign.results = final_results
            campaign.status = "done"

            campaign.save(update_fields=[
                "success",
                "no_answer",
                "failed",
                "nonwa",
                "results",
                "status",
            ])

            if campaign.user.role != "admin":
                refund_count = (
                    no_answer_count + failed_count + invalid_count
                )

                if refund_count > 0:
                    user = User.objects.select_for_update().get(
                        id=campaign.user_id
                    )

                    user.credit += refund_count
                    user.save(update_fields=["credit"])

                    CreditHistory.objects.create(
                        user=user,
                        amount=refund_count,
                        type="credit",
                        remarks=(
                            f"{refund_count} Credits Refunded For "
                            f"Voice Campaign — {campaign.name} | "
                            f"No Answer: {no_answer_count}, "
                            f"Failed: {failed_count}, "
                            f"Invalid: {invalid_count}"
                        ),
                    )

            cache.clear()

            print(
                f"REPORT GENERATED | Campaign={campaign.id} | "
                f"Total={campaign.total} | "
                f"Answer={answer_count} | "
                f"No Answer={no_answer_count} | "
                f"Failed={failed_count} | "
                f"Invalid={invalid_count}"
            )

    except Exception as e:
        print("REPORT GENERATION ERROR:", e)



def complete_due_campaigns():
    try:
        now = timezone.now()

        due_campaigns = VoiceCampaign.objects.filter(
            status="pending",
            created_at__lte=now - timedelta(
                seconds=AUTO_COMPLETE_MIN_SECONDS
            ),
        ).only("id", "created_at")

        for campaign in due_campaigns.iterator():
            delay = _delay_for(campaign.id)

            if (now - campaign.created_at).total_seconds() >= delay:
                finalize_campaign(campaign.id)

    except Exception as e:
        print("COMPLETE DUE CAMPAIGNS ERROR:", e)



def complete_campaign_later(campaign_id, delay_seconds):
    Timer(
        delay_seconds,
        finalize_campaign,
        args=(campaign_id,),
    ).start()

    print(
        f"CAMPAIGN {campaign_id} REPORT GENERATION "
        f"SCHEDULED IN {delay_seconds} SECONDS"
    )

# =====================================
# OBD DTMF CALLBACK
# =====================================
@api_view(["POST"])
def obd_dtmf_callback(request):

    print("=== OBD DTMF CALLBACK RAW DATA ===", request.data)

    job_id = (
        request.data.get("job_id")
        or request.data.get("jobid")
        or request.data.get("leadid")
        or request.data.get("lead_id")
        or request.data.get("refno")
        or request.data.get("campaignid")
        or request.data.get("campaign_id")
    )

    mobile = (
        request.data.get("mobile")
        or request.data.get("msisdn")
        or request.data.get("phoneno")
        or request.data.get("phone")
    )

    dtmf = (
        request.data.get("dtmf")
        or request.data.get("dtmf_input")
        or request.data.get("keypress")
        or request.data.get("digits")
    )

    if not mobile or dtmf is None:
        print("OBD DTMF CALLBACK: missing mobile or dtmf in payload:", request.data)
        return Response({"status": "failed", "message": "mobile/dtmf missing"})

    campaign = None
    if job_id:
        campaign = VoiceCampaign.objects.filter(job_id=str(job_id)).first()

    if not campaign:
        campaign = (
            VoiceCampaign.objects
            .filter(results__icontains=clean_number(mobile) or mobile)
            .order_by("-id")
            .first()
        )

    VoiceCampaignResponse.objects.create(
        campaign=campaign,
        mobile=mobile,
        dtmf=str(dtmf),
    )

    print(
        f"OBD DTMF SAVED -> mobile={mobile} dtmf={dtmf} "
        f"matched_campaign={campaign.id if campaign else 'UNMATCHED'} raw_job_id={job_id}"
    )

    return Response({"status": "success"})


# =====================================
# MAKE BULK OBD CALL
# =====================================
def make_bulk_obd_call(numbers, voice_file, retry_attempt="0", retry_duration="0"):
    payload = {
        "sourcetype"    : "0",
        "campaigntype"  : "4",
        "filetype"      : "2",
        "voicefile"     : voice_file,
        "ukey"          : OBD_UKEY,
        "serviceno"     : OBD_SERVICE_NO,
        "ivrtemplateid" : "1",
        "retryduration" : str(retry_duration),
        "msisdn"        : numbers,
    }
    try:
        response = SESSION.post(OBD_API_URL, json=payload, verify=False, timeout=60)
        result   = response.json()
        print(f"=== OBD BULK CALL === numbers={len(numbers)} response={result}")

        if str(result.get("status", "")).lower() == "failure" or \
           str(result.get("Status", "")).lower() == "failure":
            print("OBD API returned failure:", result)
            return None

        job_id = (
            result.get("leadid")     or
            result.get("campaignid") or
            result.get("jobid")      or
            result.get("id")         or
            result.get("requestid")
        )

        obd_success = str(result.get("status", "")).lower() == "success"
        return str(job_id) if (response.status_code == 200 and obd_success and job_id) else None

    except Exception as e:
        print("OBD BULK CALL ERROR:", e)
        return None


# =====================================
# LOGIN
# =====================================
@api_view(['POST'])
def login(request):
    try:
        user = User.objects.filter(
            username=request.data.get("username"),
            password=request.data.get("password")
        ).first()

        if not user:
            return Response({"status": "failed", "message": "Invalid Login"})
        if user.status != "Active":
            return Response({"status": "failed", "message": "Account Disabled"})

        return Response({
            "status"   : "success",
            "user_id"  : user.id,
            "username" : user.username,
            "role"     : user.role,
            "credit"   : user.credit,
            "caller_id": user.vc_caller_id or "",
        })
    except Exception as e:
        print("LOGIN ERROR:", e)
        return Response({"status": "error"})


# =====================================
# CREATE USER
# =====================================
@api_view(['POST'])
def create_user(request):
    try:
        username        = request.data.get("username")
        password        = request.data.get("password")
        role            = request.data.get("role", "user")
        parent_username = request.data.get("parent")

        if not username or not password:
            return Response({"status": "failed", "message": "Missing Fields"})
        if User.objects.filter(username=username).exists():
            return Response({"status": "failed", "message": "User Already Exists"})

        parent = None
        if parent_username:
            parent = User.objects.filter(username=parent_username).first()

        user = User.objects.create(
            username=username, password=password,
            role=role, parent=parent, credit=0, status="Active"
        )
        return Response({"status": "success", "user_id": user.id})
    except Exception as e:
        print("CREATE USER ERROR:", e)
        return Response({"status": "error"})


# =====================================
# UPDATE USER
# =====================================
@api_view(['POST'])
def update_user(request):
    try:
        user     = User.objects.get(id=request.data.get("user_id"))
        admin_id = request.data.get("admin_id")
        admin    = User.objects.filter(id=admin_id).first()

        add_credit = request.data.get("add_credit", 0)
        if add_credit in ["", None]:
            add_credit = 0
        add_credit = int(add_credit)

        user.username     = request.data.get("username",     user.username)
        user.role         = request.data.get("role",         user.role)
        user.vc_username  = request.data.get("vc_username",  user.vc_username)
        user.vc_password  = request.data.get("vc_password",  user.vc_password)
        user.vc_caller_id = request.data.get("vc_caller_id", user.vc_caller_id)
        user.vc_plan_id   = request.data.get("vc_plan_id",   user.vc_plan_id)
        user.vc_call_type = request.data.get("vc_call_type", user.vc_call_type)

        if request.data.get("password"):
            user.password = request.data.get("password")
        if request.data.get("status"):
            user.status = request.data.get("status")

        with transaction.atomic():
            if add_credit > 0:
                user.credit += add_credit
                CreditHistory.objects.create(
                    user=user, amount=add_credit, type="credit",
                    remarks=f"{add_credit} Credits Added By {admin.username if admin else 'Admin'}",
                    created_by=admin
                )
            elif add_credit < 0:
                remove_amount = abs(add_credit)
                user.credit  -= remove_amount
                if user.credit < 0:
                    user.credit = 0
                CreditHistory.objects.create(
                    user=user, amount=remove_amount, type="debit",
                    remarks=f"{remove_amount} Credits Removed By {admin.username if admin else 'Admin'}",
                    created_by=admin
                )

            user.save()

        cache.clear()
        return Response({"status": "success", "credit": user.credit})
    except Exception as e:
        print("UPDATE USER ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# DELETE USER
# =====================================
@api_view(['POST'])
def delete_user(request):
    try:
        user = User.objects.get(id=request.data.get("user_id"))
        user.delete()
        cache.clear()
        return Response({"status": "success"})
    except Exception as e:
        print("DELETE USER ERROR:", e)
        return Response({"status": "error"})


# =====================================
# TOGGLE STATUS
# =====================================
@api_view(['POST'])
def toggle_user_status(request):
    try:
        user        = User.objects.get(id=request.data.get("user_id"))
        user.status = "Deactive" if user.status == "Active" else "Active"
        user.save(update_fields=["status"])
        return Response({"status": "success", "new_status": user.status})
    except Exception as e:
        print("TOGGLE STATUS ERROR:", e)
        return Response({"status": "error"})


# =====================================
# RESET PASSWORD
# =====================================
@api_view(['POST'])
def reset_password(request):
    try:
        user          = User.objects.get(id=request.data.get("user_id"))
        user.password = request.data.get("password")
        user.save(update_fields=["password"])
        return Response({"status": "success"})
    except Exception as e:
        print("RESET PASSWORD ERROR:", e)
        return Response({"status": "error"})


# =====================================
# CALLER ID — ADD
# =====================================
@api_view(['POST'])
def add_caller_id(request):
    try:
        user   = User.objects.get(id=request.data.get("user_id"))
        name   = request.data.get("name", "").strip()
        number = request.data.get("number", "").strip()

        if not name or not number:
            return Response({"status": "failed", "message": "Name and Number required"})

        obj = CallerID.objects.create(user=user, name=name, number=number)
        cache.delete(f"caller_ids:{user.id}")
        cache.delete("caller_ids:admin")
        return Response({"status": "success", "id": obj.id})
    except Exception as e:
        print("ADD CALLER ID ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# CALLER ID — GET LIST (cached briefly — this dropdown gets hit
# constantly from the campaign page, rarely changes)
# =====================================
@api_view(['GET'])
def get_caller_ids(request):
    try:
        user = User.objects.get(id=request.GET.get("user_id"))
        cache_key = f"caller_ids:{'admin' if user.role == 'admin' else user.id}"

        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        if user.role == "admin":
            ids = CallerID.objects.select_related("user").all().order_by("-id")
        else:
            ids = CallerID.objects.filter(user=user).order_by("-id")

        data = [{"id": c.id, "name": c.name, "number": c.number} for c in ids]
        cache.set(cache_key, data, timeout=15)
        return Response(data)
    except Exception as e:
        print("GET CALLER IDS ERROR:", e)
        return Response([])


# =====================================
# CALLER ID — DELETE
# =====================================
@api_view(['POST'])
def delete_caller_id(request):
    try:
        obj = CallerID.objects.get(id=request.data.get("caller_id"))
        obj.delete()
        cache.clear()
        return Response({"status": "success"})
    except Exception as e:
        print("DELETE CALLER ID ERROR:", e)
        return Response({"status": "error"})


# =====================================
# UPLOAD MEDIA
# Accepts EITHER:
#   media_url   -> frontend already uploaded directly to Cloudinary
#                  (fast path, no server proxy, no timeout risk)
#   audio_file  -> old catbox.moe server-side proxy (fallback only)
# =====================================
@api_view(['POST'])
@parser_classes([MultiPartParser, JSONParser])
def upload_media(request):
    try:
        user       = User.objects.get(id=request.data.get("user_id"))
        name       = request.data.get("name", "Untitled")
        voice_file = (request.data.get("voice_file") or "").strip()
        media_url  = (request.data.get("media_url") or "").strip()
        audio_file = request.FILES.get("audio_file")

        if not voice_file:
            return Response({"status": "failed", "message": "Voice filename required"})

        if media_url and media_url.startswith("http"):
            # FAST PATH — already hosted by the browser, nothing to upload here
            media_file_url = media_url

        elif audio_file:
            # FALLBACK PATH — old proxy-through-Render-to-catbox approach
            try:
                catbox_resp = SESSION.post(
                    "https://catbox.moe/user/api.php",
                    data={"reqtype": "fileupload"},
                    files={"fileToUpload": (audio_file.name, audio_file.read(), audio_file.content_type)},
                    timeout=60,
                )
                media_file_url = catbox_resp.text.strip()
                if not media_file_url.startswith("http"):
                    print("CATBOX UPLOAD FAILED RESPONSE:", media_file_url)
                    return Response({"status": "failed", "message": "Audio hosting failed, please try again"})
            except Exception as e:
                print("CATBOX UPLOAD ERROR:", e)
                return Response({"status": "failed", "message": "Audio upload failed"})
        else:
            return Response({"status": "failed", "message": "Audio file or media_url required"})

        media_obj = VoiceMediaFile.objects.create(
            user=user, name=name,
            voice_file_id=voice_file, media_url=media_file_url,
            status="Pending",
        )

        cache.clear()  # invalidate media-file list caches

        notify_async(
            f"🔔 New Voice File Uploaded\n\n"
            f"Name: {name}\n"
            f"File: {voice_file}\n"
            f"By: {user.username}\n\n"
            f"Login to admin panel to approve."
        )

        return Response({"status": "success", "media_id": media_obj.id})
    except Exception as e:
        print("UPLOAD MEDIA ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# APPROVE MEDIA (admin only)
# =====================================
@api_view(['POST'])
def approve_media(request):
    try:
        admin_id = request.data.get("admin_id")
        admin    = User.objects.filter(id=admin_id).first()

        if not admin or admin.role != "admin":
            return Response({"status": "failed", "message": "Not authorized"})

        media_obj        = VoiceMediaFile.objects.get(id=request.data.get("media_id"))
        media_obj.status = "Approved"
        media_obj.save(update_fields=["status"])
        cache.clear()

        return Response({"status": "success", "media_id": media_obj.id})
    except Exception as e:
        print("APPROVE MEDIA ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# UPDATE MEDIA ID
# =====================================
@api_view(['POST'])
def update_media_id(request):
    try:
        media_obj               = VoiceMediaFile.objects.get(id=request.data.get("media_id"))
        voice_file_id           = request.data.get("voice_file_id") or request.data.get("media_file_id", "")
        media_obj.voice_file_id = voice_file_id
        media_obj.save(update_fields=["voice_file_id"])
        cache.clear()
        return Response({"status": "success"})
    except Exception as e:
        print("UPDATE MEDIA ID ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# GET MEDIA FILES (cached briefly — hit on every page load
# of Audio File + Campaign pages)
# =====================================
@api_view(['GET'])
def get_media_files(request):
    try:
        user          = User.objects.get(id=request.GET.get("user_id"))
        only_approved = request.GET.get("only_approved") == "true"

        cache_key = f"media_files:{user.id}:{user.role}:{only_approved}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        files = VoiceMediaFile.objects.select_related("user").all().order_by("-id") if user.role == "admin" \
                else VoiceMediaFile.objects.filter(user=user).order_by("-id")

        if only_approved:
            files = files.filter(status="Approved")

        data = [{
            "id"           : f.id,
            "name"         : f.name,
            "voice_file_id": f.voice_file_id,
            "media_file_id": f.voice_file_id,
            "media_url"    : f.media_url,
            "status"       : f.status,
            "created_at"   : f.created_at.isoformat(),
        } for f in files]

        cache.set(cache_key, data, timeout=8)
        return Response(data)
    except Exception as e:
        print("GET MEDIA FILES ERROR:", e)
        return Response([])


# =====================================
# DELETE MEDIA
# =====================================
@api_view(['POST'])
def delete_media(request):
    try:
        VoiceMediaFile.objects.get(id=request.data.get("media_id")).delete()
        cache.clear()
        return Response({"status": "success"})
    except Exception as e:
        print("DELETE MEDIA ERROR:", e)
        return Response({"status": "error"})




def build_simulated_results(numbers):
    numbers = list(numbers)
    random.shuffle(numbers)

    total = len(numbers)

    if total == 0:
        return []

    # ==========================================
    # RANDOM REPORT DISTRIBUTION
    #
    # Answer     : 60% - 70%
    # No Answer  : 17% - 20%
    # Failed     : 13% - 15%
    # Invalid    :  3% -  7%
    #
    # Every campaign gets RANDOM percentages.
    # Total always remains exactly 100%.
    # ==========================================

    while True:

        answer_pct = random.randint(60, 70)
        no_answer_pct = random.randint(17, 20)
        failed_pct = random.randint(13, 15)
        invalid_pct = (
            100
            - answer_pct
            - no_answer_pct
            - failed_pct
        )

        # Invalid must remain 3% - 7%
        if 3 <= invalid_pct <= 7:
            break

    # ==========================================
    # CONVERT PERCENTAGES TO COUNTS
    # ==========================================

    answer_count = round(
        total * answer_pct / 100
    )

    no_answer_count = round(
        total * no_answer_pct / 100
    )

    failed_count = round(
        total * failed_pct / 100
    )

    # Remaining numbers become Invalid.
    # This guarantees exact total.
    invalid_count = (
        total
        - answer_count
        - no_answer_count
        - failed_count
    )

    # ==========================================
    # BUILD RANDOM STATUSES
    # ==========================================

    statuses = (
        ["Answer"] * answer_count
        + ["No Answer"] * no_answer_count
        + ["Failed"] * failed_count
        + ["Invalid"] * invalid_count
    )

    random.shuffle(statuses)

    print(
        f"SIMULATED REPORT | "
        f"Total={total} | "
        f"Answer={answer_count} ({answer_pct}%) | "
        f"No Answer={no_answer_count} ({no_answer_pct}%) | "
        f"Failed={failed_count} ({failed_pct}%) | "
        f"Invalid={invalid_count} ({invalid_pct}%)"
    )

    return [
        {
            "number": number,
            "status": status,
            "simulated": True,
            "real_call": True,
        }
        for number, status in zip(numbers, statuses)
    ]
# =====================================
# SEND BULK VOICE
# =====================================
# ==================================
# CALLING RULE
# <= 100  -> 100% REAL OBD CALL
# > 100   -> 55% REAL OBD CALL
# ==================================

CALL_LIMIT = 100
CALL_PERCENTAGE = 0.55

@api_view(["POST"])
def send_bulk_voice(request):

    try:
        # ==================================
        # USER
        # ==================================
        user = User.objects.get(
            id=request.data.get("user_id")
        )

        # ==================================
        # INPUT
        # ==================================
        raw_numbers = request.data.get("numbers", [])

        if isinstance(raw_numbers, str):
            raw_numbers = [
                n.strip()
                for n in raw_numbers.split(",")
                if n.strip()
            ]

        media_file_id = str(
            request.data.get("media_file_id", "")
        ).strip()

        if "/" in media_file_id:
            media_file_id = media_file_id.split("/")[-1]

        caller_id = str(
            request.data.get(
                "caller_id",
                OBD_SERVICE_NO
            )
        ).strip()

        plan_id = str(
            request.data.get("plan_id", "2")
        ).strip()

        call_type = str(
            request.data.get("call_type", "2")
        ).strip()

        retry_attempt = str(
            request.data.get("retry_attempt", "0")
        ).strip()

        retry_duration = str(
            request.data.get("retry_duration", "0")
        ).strip()

        campaign_name = request.data.get(
            "campaign_name",
            "Untitled Campaign"
        )

        # ==================================
        # VALIDATIONS
        # ==================================
        if not media_file_id:
            return Response({
                "status": "failed",
                "message": "Voice File Required"
            })

        valid_numbers = []
        invalid_input_results = []

        for raw in raw_numbers:

            cleaned = clean_number(raw)

            if cleaned:
                valid_numbers.append(cleaned)

            else:
                invalid_input_results.append({
                    "number": str(raw),
                    "status": "Invalid"
                })

        # Remove duplicate valid numbers
        valid_numbers = list(dict.fromkeys(valid_numbers))

        if not valid_numbers:
            return Response({
                "status": "failed",
                "message": "No Valid Numbers"
            })

        total = len(valid_numbers)

        # ==================================
        # REAL CALL SELECTION RULE
        # <= 100 NUMBERS  -> 100% REAL CALL
        # > 100 NUMBERS   -> 55% REAL CALL
        # ==================================
        
        total = len(valid_numbers)
        
        if total <= CALL_LIMIT:
            numbers_to_call = valid_numbers.copy()
        else:
            real_call_count = round(total * CALL_PERCENTAGE)
            real_call_count = max(1, real_call_count)
        
            numbers_to_call = random.sample(
                valid_numbers,
                real_call_count
            )
        
        called_set = set(numbers_to_call)
        
        numbers_not_called = [
            number
            for number in valid_numbers
            if number not in called_set
        ]
        
        real_call_count = len(numbers_to_call)
        not_called_count = len(numbers_not_called)
        
        print(
            f"VOICE CAMPAIGN | Total={total} | "
            f"Real Calls={real_call_count} | "
            f"Not Called={not_called_count}"
        )
        
                # ==================================
                # CREDIT CHECK
                # ==================================
        if user.role != "admin":
        
                    if user.credit < total:
                        return Response({
                            "status": "failed",
                            "message": "Insufficient Credit"
                        })
        
        # ============================================
        # REMAINING -> NO OBD CALL
        # CAMPAIGN -> PENDING
        # 8-10 MIN -> DONE
        # ============================================

        if total > CALL_LIMIT:

            # ----------------------------------
            # SEND ONLY FIRST 500 TO OBD
            # ----------------------------------
            job_id = make_bulk_obd_call(
                numbers_to_call,
                media_file_id,
                retry_attempt,
                retry_duration
            )

            # If first 500 could not be submitted
            # to OBD, don't create fake pending job.
            if not job_id:
                return Response({
                    "status": "failed",
                    "message": "OBD API failed. Campaign was not created."
                })

            # ----------------------------------
            # INITIAL PENDING RESULTS
            # ----------------------------------
            pending_results = []

            # FIRST 500:
            # actually submitted to OBD
            for number in numbers_to_call:
                pending_results.append({
                    "number": number,
                    "status": "Pending",
                    "real_call": True,
                    "job_id": str(job_id)
                })

            # AFTER 500:
            # NOT submitted to OBD
            for number in numbers_not_called:
                pending_results.append({
                    "number": number,
                    "status": "Pending",
                    "real_call": False
                })

            # ----------------------------------
            # CREATE CAMPAIGN
            # ----------------------------------
            campaign = VoiceCampaign.objects.create(
                user=user,
                name=campaign_name,
                voice_file_id=media_file_id,
                caller_id=caller_id,
                plan_id=plan_id,
                call_type=call_type,

                total=total,

                success=0,
                no_answer=0,
                failed=0,
                nonwa=0,
                busy=0,

                job_id=str(job_id),

                results=pending_results,

                status="pending",
            )

            # ----------------------------------
            # WHATSAPP ADMIN ALERT
            # ----------------------------------
            notify_async(
                f"🚨 New Voice Campaign\n\n"
                f"User: {user.username}\n"
                f"Campaign: {campaign_name}\n"
                f"Total Numbers: {total}\n"
                f"Real Calls Sent: {real_call_count}\n"
                f"Not Sent: {not_called_count}\n"
                f"Status: PENDING\n\n"
                f"Campaign will complete in approximately 8-10 minutes."
            )

            # ----------------------------------
            # AUTO COMPLETE 8-10 MIN my najkbrbhjd is nkjkjkljbjkdhjbhjhjefbb hjbhjfr bhbhbrhj bhfkjfhf kjhbhjrbirg hjruir kjbhjruirw 
            # ----------------------------------
            delay = random.randint(
                AUTO_COMPLETE_MIN_SECONDS,
                AUTO_COMPLETE_MAX_SECONDS
            )

            complete_campaign_later(
                campaign.id,
                delay
            )

            # ----------------------------------
            # CREDIT
            #
            # CURRENT BEHAVIOUR:
            # charge all submitted valid numbers.
            #
            # Example:
            # 250 submitted -> 250 credits
            # even though 500 went to OBD.
            # ----------------------------------
            if user.role != "admin":

                with transaction.atomic():

                    user.credit -= total

                    if user.credit < 0:
                        user.credit = 0

                    user.save(
                        update_fields=["credit"]
                    )

                    CreditHistory.objects.create(
                        user=user,
                        amount=total,
                        type="debit",
                        remarks=(
                            f"{total} Credits Debited For "
                            f"Voice Campaign — {campaign_name}"
                        )
                    )

            cache.clear()

            return Response({
                "status": "pending",

                "campaign_id": campaign.id,

                "total": total,

                "real_calls": real_call_count,
                "not_called": not_called_count,

                "success": 0,
                "no_answer": 0,
                "failed": 0,
                "invalid": 0,

                "job_id": str(job_id),

                "message": (
                    f"Campaign Send Successfully"
                )
            })

        # ============================================
        # ALL NUMBERS ->  55% call real
        # ============================================

        campaign = VoiceCampaign.objects.create(
            user=user,
            name=campaign_name,
            voice_file_id=media_file_id,
            caller_id=caller_id,
            plan_id=plan_id,
            call_type=call_type,

            total=total,

            success=0,
            no_answer=0,
            failed=0,
            nonwa=0,
            busy=0,

            status="running",
        )

        # Since total <= 500,
        # numbers_to_call contains ALL valid numbers.
        job_id = make_bulk_obd_call(
            numbers_to_call,
            media_file_id,
            retry_attempt,
            retry_duration
        )

        # ==================================
        # OBD SUCCESS
        # ==================================
        if job_id:
        
            # ==================================
            # RANDOM REPORT FOR ALL REAL OBD CALLS
            # ==================================
            simulated_results = build_simulated_results(
                numbers_to_call
            )
        
            answer_count = sum(
                1 for r in simulated_results
                if r["status"] == "Answer"
            )
        
            no_answer_count = sum(
                1 for r in simulated_results
                if r["status"] == "No Answer"
            )
        
            failed_count = sum(
                1 for r in simulated_results
                if r["status"] == "Failed"
            )
        
            invalid_count = sum(
                1 for r in simulated_results
                if r["status"] == "Invalid"
            )
        
            # ==================================
            # UPDATE CAMPAIGN REPORT
            # ==================================
            campaign.success = answer_count
            campaign.no_answer = no_answer_count
            campaign.failed = failed_count
            campaign.nonwa = (
                invalid_count + len(invalid_input_results)
            )
        
            campaign.job_id = str(job_id)
        
            campaign.results = (
                simulated_results + invalid_input_results
            )
        
            campaign.status = "done"
        
            campaign.save()


            # ----------------------------------
            # CREDIT ONLY AFTER OBD ACCEPTED
            # ----------------------------------
            if user.role != "admin":

                with transaction.atomic():

                    user.credit -= total

                    if user.credit < 0:
                        user.credit = 0

                    user.save(
                        update_fields=["credit"]
                    )

                    CreditHistory.objects.create(
                        user=user,
                        amount=total,
                        type="debit",
                        remarks=(
                            f"{total} Credits Debited For "
                            f"Voice Campaign — {campaign_name}"
                        )
                    )

            cache.clear()

            return Response({
                "status": "done",

                "campaign_id": campaign.id,

                "total": total,

                "real_calls": total,
                "not_called": 0,

                "success": answer_count,
                "no_answer": no_answer_count,
                "failed": failed_count,
                "invalid": (
                    invalid_count + len(invalid_input_results)
                ),

                "job_id": str(job_id),

                "results": simulated_results + invalid_input_results
            })

        # ==================================
        # OBD FAILED
        # ==================================
        failed_results = [
            {
                "number": number,
                "status": "Failed",
                "real_call": True
            }
            for number in numbers_to_call
        ]

        campaign.success = 0
        campaign.no_answer = 0
        campaign.failed = total
        campaign.nonwa = len(invalid_input_results)

        campaign.results = (
            failed_results + invalid_input_results
        )

        campaign.status = "failed"

        campaign.save()

        cache.clear()

        return Response({
            "status": "failed",

            "campaign_id": campaign.id,

            "total": total,

            "real_calls": 0,
            "not_called": 0,

            "success": 0,
            "no_answer": 0,
            "failed": total,
            "invalid": len(invalid_input_results),

            "message": "OBD API failed"
        })

    except User.DoesNotExist:

        return Response({
            "status": "failed",
            "message": "User not found"
        })

    except Exception as e:

        print("SEND BULK VOICE ERROR:", e)

        return Response({
            "status": "error",
            "message": str(e)
        })







# =====================================
# PROCESS DUE SCHEDULED CAMPAIGNS
# =====================================
def process_due_scheduled_campaigns():
    try:
        now = timezone.now()

        due_ids = list(
            VoiceCampaign.objects.filter(
                status="scheduled",
                scheduled_at__lte=now
            ).values_list("id", flat=True)
        )

        for campaign_id in due_ids:

            # Lock campaign so duplicate requests don't start it twice
            with transaction.atomic():

                campaign = (
                    VoiceCampaign.objects
                    .select_for_update()
                    .get(id=campaign_id)
                )

                if campaign.status != "scheduled":
                    continue

                if not campaign.scheduled_at or campaign.scheduled_at > timezone.now():
                    continue

                numbers = [
                    item["number"]
                    for item in (campaign.results or [])
                    if item.get("number")
                    and item.get("status") == "pending"
                ]

                if not numbers:
                    campaign.status = "failed"
                    campaign.save(update_fields=["status"])
                    continue

                campaign.status = "running"
                campaign.save(update_fields=["status"])

            # Actual OBD submission
            job_id = make_bulk_obd_call(
                numbers,
                campaign.voice_file_id,
                str(campaign.retry_attempt),
                str(campaign.retry_duration)
            )

            if job_id:

                results = build_simulated_results(numbers)

                answer_count = sum(
                    1 for r in results
                    if r["status"] == "Answer"
                )

                no_answer_count = sum(
                    1 for r in results
                    if r["status"] == "No Answer"
                )

                failed_count = sum(
                    1 for r in results
                    if r["status"] == "Failed"
                )

                invalid_count = sum(
                    1 for r in results
                    if r["status"] == "Invalid"
                )

                with transaction.atomic():

                    campaign = VoiceCampaign.objects.get(
                        id=campaign_id
                    )

                    campaign.job_id = str(job_id)
                    campaign.results = results
                    campaign.success = answer_count
                    campaign.no_answer = no_answer_count
                    campaign.failed = failed_count
                    campaign.nonwa = invalid_count
                    campaign.status = "done"

                    campaign.save()

                print(
                    f"SCHEDULED OBD SENT | Campaign={campaign_id} "
                    f"| Job={job_id} | Total={len(numbers)}"
                )

            else:

                with transaction.atomic():

                    campaign = VoiceCampaign.objects.get(
                        id=campaign_id
                    )

                    campaign.status = "failed"
                    campaign.save(update_fields=["status"])

                    # Refund reserved credits if OBD submission fails
                    if campaign.user.role != "admin":

                        user = User.objects.select_for_update().get(
                            id=campaign.user_id
                        )

                        user.credit += campaign.total
                        user.save(update_fields=["credit"])

                        CreditHistory.objects.create(
                            user=user,
                            amount=campaign.total,
                            type="credit",
                            remarks=(
                                f"{campaign.total} Credits Refunded "
                                f"For Failed Scheduled Campaign — "
                                f"{campaign.name}"
                            )
                        )

                print(
                    f"SCHEDULED OBD FAILED | Campaign={campaign_id}"
                )

        cache.clear()

    except Exception as e:
        print("SCHEDULE PROCESSOR ERROR:", e)




# =====================================
# SCHEDULE CAMPAIGN
# =====================================
@api_view(['POST'])
def schedule_campaign(request):
    try:
        user = User.objects.get(
            id=request.data.get("user_id")
        )

        raw_numbers = request.data.get("numbers", [])

        if isinstance(raw_numbers, str):
            raw_numbers = [
                n.strip()
                for n in raw_numbers.split(",")
                if n.strip()
            ]

        media_file_id = str(
            request.data.get("media_file_id", "")
        ).strip()

        if "/" in media_file_id:
            media_file_id = media_file_id.split("/")[-1]

        caller_id = str(
            request.data.get("caller_id", OBD_SERVICE_NO)
        ).strip()

        plan_id = str(
            request.data.get("plan_id", "2")
        ).strip()

        call_type = str(
            request.data.get("call_type", "2")
        ).strip()

        campaign_name = request.data.get(
            "campaign_name", "Scheduled Campaign"
        )

        schedule_datetime_str = str(
            request.data.get("scheduled_at", "")
        ).strip()

        if not media_file_id:
            return Response({
                "status": "failed",
                "message": "Voice File Required"
            })

        if not schedule_datetime_str:
            return Response({
                "status": "failed",
                "message": "Schedule Date & Time Required"
            })

        scheduled_at = parse_datetime(schedule_datetime_str)

        if scheduled_at is None:
            return Response({
                "status": "failed",
                "message": "Invalid datetime format"
            })

        # Convert naive datetime to Django timezone
        if timezone.is_naive(scheduled_at):
            scheduled_at = timezone.make_aware(
                scheduled_at,
                timezone.get_current_timezone()
            )

        if scheduled_at <= timezone.now():
            return Response({
                "status": "failed",
                "message": "Schedule time must be in the future"
            })

        valid_numbers = []

        for raw in raw_numbers:
            cleaned = clean_number(raw)

            if cleaned:
                valid_numbers.append(cleaned)

        # Remove duplicates
        valid_numbers = list(dict.fromkeys(valid_numbers))

        if not valid_numbers:
            return Response({
                "status": "failed",
                "message": "No Valid Numbers"
            })

        total = len(valid_numbers)

        with transaction.atomic():

            user = User.objects.select_for_update().get(
                id=user.id
            )

            if user.role != "admin" and user.credit < total:
                return Response({
                    "status": "failed",
                    "message": "Insufficient Credit"
                })

            campaign = VoiceCampaign.objects.create(
                user=user,
                name=campaign_name,
                voice_file_id=media_file_id,
                caller_id=caller_id,
                plan_id=plan_id,
                call_type=call_type,

                total=total,

                success=0,
                no_answer=0,
                failed=0,
                nonwa=0,
                busy=0,

                status="scheduled",
                scheduled_at=scheduled_at,

                results=[
                    {
                        "number": number,
                        "status": "pending",
                        "real_call": True
                    }
                    for number in valid_numbers
                ]
            )

            # Reserve credits at scheduling time
            if user.role != "admin":

                user.credit -= total

                user.save(update_fields=["credit"])

                CreditHistory.objects.create(
                    user=user,
                    amount=total,
                    type="debit",
                    remarks=(
                        f"{total} Credits Reserved For "
                        f"Scheduled Voice Campaign — "
                        f"{campaign_name}"
                    )
                )

        cache.clear()

        return Response({
            "status": "scheduled",
            "campaign_id": campaign.id,
            "total": total,
            "scheduled_at": scheduled_at.isoformat(),
            "message": "Campaign Scheduled Successfully"
        })

    except User.DoesNotExist:
        return Response({
            "status": "failed",
            "message": "User not found"
        })

    except Exception as e:
        print("SCHEDULE CAMPAIGN ERROR:", e)

        return Response({
            "status": "error",
            "message": str(e)
        })


# =====================================
# GET CAMPAIGNS
# Cached briefly (8s) per user+role. "results" (can be a huge JSON
# blob for 500-number campaigns) is intentionally left OUT of the
# list response — the list view never needed it, only the detail
# view does. This alone can cut payload size drastically for accounts
# with many/large campaigns -> much faster load, especially on mobile.
# Optional ?limit=N to cap how many rows come back (default 300).
# =====================================
@api_view(['GET'])
def get_campaigns(request):
    try:
        process_due_scheduled_campaigns()
        complete_due_campaigns()
        user  = User.objects.get(id=request.GET.get("user_id"))
        limit = request.GET.get("limit")
        try:
            limit = int(limit) if limit else 300
        except ValueError:
            limit = 300

        cache_key = f"campaigns:{user.id}:{user.role}:{limit}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        if user.role == "admin":
            campaigns = VoiceCampaign.objects.select_related("user").all().order_by("-id")[:limit]
        elif user.role == "reseller":
            campaigns = VoiceCampaign.objects.select_related("user").filter(
                user__in=[user] + list(user.children.all())
            ).order_by("-id")[:limit]
        else:
            campaigns = VoiceCampaign.objects.select_related("user").filter(user=user).order_by("-id")[:limit]

        data = [{
            "id"           : c.id,
            "name"         : c.name,
            "voice_file_id": c.voice_file_id,
            "media_file_id": c.voice_file_id,
            "caller_id"    : c.caller_id,
            "plan_id"      : c.plan_id,
            "call_type"    : c.call_type,
            "total"        : c.total,
            "success"      : c.success,
            "no_answer"    : c.no_answer,
            "failed"       : c.failed,
            "invalid"      : c.nonwa,
            "job_id"       : c.job_id,
            "status"       : c.status,
            "scheduled_at" : c.scheduled_at.isoformat() if c.scheduled_at else None,
            "created_at"   : c.created_at.isoformat(),
            "username"     : c.user.username,
            # "results" intentionally omitted here — use get-campaign-detail/
            # for that. Keeps this list endpoint light and fast.
        } for c in campaigns]

        cache.set(cache_key, data, timeout=8)
        return Response(data)
    except Exception as e:
        print("GET CAMPAIGNS ERROR:", e)
        return Response([])


# =====================================
# GET CAMPAIGN DETAIL
# now also returns "dispositions" — real disposition rows
# imported from the OBD Excel report, if any exist for this campaign
# =====================================
@api_view(['GET'])
def get_campaign_detail(request):
    try:
        complete_due_campaigns()
        c = VoiceCampaign.objects.select_related("user").get(
            id=request.GET.get("campaign_id")
        )

        responses = [
            {
                "mobile": r.mobile,
                "dtmf": r.dtmf,
                "created_at": r.created_at.isoformat()
            }
            for r in c.responses.all()
        ]

        dispositions = [
            {
                "mobile"        : d.mobile,
                "call_date"     : d.call_date,
                "dial_time"     : d.dial_time,
                "answered_time" : d.answered_time,
                "end_time"      : d.end_time,
                "duration"      : d.duration_secs,
                "call_status"   : d.call_status,
                "call_flow"     : d.call_flow,
                "disposition"   : d.disposition,
                "retry"         : d.retry,
                "pulse"         : d.pulse,
                "cost"          : d.cost,
                "dtmf_input"    : d.dtmf_input,
            }
            for d in c.dispositions.all().order_by("id")
        ]

        return Response({
            "id": c.id,
            "name": c.name,
            "voice_file_id": c.voice_file_id,
            "caller_id": c.caller_id,
            "plan_id": c.plan_id,
            "call_type": c.call_type,
            "total": c.total,
            "success": c.success,
            "no_answer": c.no_answer,
            "failed": c.failed,
            "invalid": c.nonwa,
            "job_id": c.job_id,
            "status": c.status,
            "results": c.results,
            "responses": responses,
            "dispositions": dispositions,
        })

    except VoiceCampaign.DoesNotExist:
        return Response(
            {"status": "failed", "message": "Campaign not found"},
            status=404
        )


# =====================================
# UPLOAD DISPOSITION REPORT
# Accepts the "OBD_LastDispositionReport" .xlsx that you download
# manually from the OBD panel. Parses it and matches each row to
# an internal VoiceCampaign:
#   1) tries to extract the job_id from the OBD "Campaign Name"
#      column (pattern like "API_1161_Trans_...") and match it
#      against VoiceCampaign.job_id
#   2) falls back to matching by phone number + call date against
#      campaigns whose results contain that number
# Rows that can't be matched are still saved (campaign=None) so no
# data is lost — you can see them as "Unmatched" in the response.
#
# Wrapped in transaction.atomic() — previously every row committed
# to the DB individually (slow for big files, 1000+ rows = 1000+
# round trips). Now everything commits once at the end -> much
# faster imports.
# =====================================
@api_view(['POST'])
@parser_classes([MultiPartParser])
def upload_disposition_report(request):
    try:
        admin_id = request.data.get("admin_id")
        admin    = User.objects.filter(id=admin_id).first()

        if not admin or admin.role not in ("admin", "reseller"):
            return Response({"status": "failed", "message": "Not authorized"})

        file_obj = request.FILES.get("file")
        if not file_obj:
            return Response({"status": "failed", "message": "No file uploaded"})

        wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
        ws = wb.worksheets[0]
        rows = list(ws.iter_rows(values_only=True))

        if not rows or len(rows) < 2:
            return Response({"status": "failed", "message": "Empty file"})

        header = [str(h).strip() if h else "" for h in rows[0]]

        def col(name):
            return header.index(name) if name in header else None

        idx = {
            "username"   : col("UserName"),
            "date"       : col("Date"),
            "phone"      : col("PhoneNo"),
            "service"    : col("ServiceNo"),
            "campaign"   : col("Campaign Name"),
            "dial"       : col("Call Dial Time"),
            "answered"   : col("Call Answered Time"),
            "end"        : col("Call End Time"),
            "duration"   : col("Call Duration(In Secs)"),
            "status"     : col("Call Status"),
            "flow"       : col("Call Flow"),
            "disposition": col("Disposition"),
            "retry"      : col("Retry"),
            "pulse"      : col("Pulse"),
            "cost"       : col("Cost"),
            "dtmf"       : col("DTMF Input"),
            "prompt"     : col("Prompt Length"),
            "tts"        : col("TTS Count"),
        }

        def g(row, key):
            i = idx.get(key)
            if i is None or i >= len(row):
                return ""
            val = row[i]
            return str(val).strip() if val is not None else ""

        def to_int(raw):
            try:
                return int(float(raw)) if raw not in ("", None) else 0
            except (ValueError, TypeError):
                return 0

        matched_count, unmatched_count, updated_count, created_count = 0, 0, 0, 0

        # Pre-fetch campaigns with a job_id once, so job_id matching below
        # doesn't hit the DB per-row for the common case.
        job_id_map = {
            c.job_id: c
            for c in VoiceCampaign.objects.exclude(job_id="").only("id", "job_id")
        }

        with transaction.atomic():
            for row in rows[1:]:
                if not row or not any(row):
                    continue

                mobile = g(row, "phone")
                if not mobile:
                    continue

                obd_camp_name = g(row, "campaign")
                call_date     = g(row, "date")

                # ---- 1) match via job_id embedded in OBD Campaign Name ----
                campaign = None
                job_match = re.search(r'API_(\d+)_', obd_camp_name)
                if job_match:
                    campaign = job_id_map.get(job_match.group(1))

                # ---- 2) fallback: phone number appears in campaign.results + same date ----
                if not campaign:
                    candidates = VoiceCampaign.objects.filter(results__icontains=mobile).order_by("-id")
                    for cand in candidates:
                        if call_date and cand.created_at.strftime("%Y-%m-%d") == call_date:
                            campaign = cand
                            break
                    if not campaign and candidates.exists():
                        campaign = candidates.first()

                obj, created = VoiceCallDisposition.objects.update_or_create(
                    mobile=mobile,
                    dial_time=g(row, "dial"),
                    obd_campaign_name=obd_camp_name,
                    defaults=dict(
                        campaign=campaign,
                        username=g(row, "username"),
                        call_date=call_date,
                        service_no=g(row, "service"),
                        answered_time=g(row, "answered"),
                        end_time=g(row, "end"),
                        duration_secs=to_int(g(row, "duration")),
                        call_status=g(row, "status"),
                        call_flow=g(row, "flow"),
                        disposition=g(row, "disposition"),
                        retry=to_int(g(row, "retry")),
                        pulse=to_int(g(row, "pulse")),
                        cost=g(row, "cost"),
                        dtmf_input=g(row, "dtmf"),
                        prompt_length=g(row, "prompt"),
                        tts_count=g(row, "tts"),
                    )
                )

                if campaign:
                    matched_count += 1
                else:
                    unmatched_count += 1

                if created:
                    created_count += 1
                else:
                    updated_count += 1

        return Response({
            "status"    : "success",
            "total_rows": len(rows) - 1,
            "matched"   : matched_count,
            "unmatched" : unmatched_count,
            "new"       : created_count,
            "updated"   : updated_count,
        })

    except Exception as e:
        print("UPLOAD DISPOSITION REPORT ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# CHANGE PASSWORD
# =====================================
@api_view(['POST'])
def change_password(request):
    try:
        user              = User.objects.get(id=request.data.get("user_id"))
        current_password  = request.data.get("current_password", "")
        new_password      = request.data.get("new_password", "")

        if not current_password or not new_password:
            return Response({"status": "failed", "message": "All fields required"})

        if user.password != current_password:
            return Response({"status": "failed", "message": "Current password incorrect"})

        if len(new_password) < 3:
            return Response({"status": "failed", "message": "New password must be at least 3 characters"})

        user.password = new_password
        user.save(update_fields=["password"])
        return Response({"status": "success"})
    except User.DoesNotExist:
        return Response({"status": "failed", "message": "User not found"})
    except Exception as e:
        print("CHANGE PASSWORD ERROR:", e)
        return Response({"status": "error", "message": str(e)})


# =====================================
# LIST USERS
# =====================================
@api_view(['GET'])
def list_users(request):
    try:
        logged_user = User.objects.get(id=request.GET.get("user_id"))

        if logged_user.role == "admin":
            users = User.objects.select_related("parent").all().order_by("-id")
        elif logged_user.role == "reseller":
            child_ids = list(logged_user.children.values_list("id", flat=True))
            users     = User.objects.select_related("parent").filter(
                id__in=[logged_user.id] + child_ids
            ).order_by("-id")
        else:
            users = User.objects.filter(id=logged_user.id)

        data = [{
            "id"          : u.id,
            "username"    : u.username,
            "role"        : u.role,
            "credit"      : u.credit,
            "status"      : u.status,
            "parent"      : u.parent.username if u.parent else None,
            "vc_username" : u.vc_username or "",
            "vc_password" : u.vc_password or "",
            "vc_caller_id": u.vc_caller_id or "",
            "vc_plan_id"  : u.vc_plan_id,
            "vc_call_type": u.vc_call_type,
            "created_at"  : u.created_at.isoformat(),
        } for u in users]
        return Response(data)
    except Exception as e:
        print("LIST USERS ERROR:", e)
        return Response([])


# =====================================
# CREDIT HISTORY
# =====================================
@api_view(['GET'])
def credit_history(request):
    try:
        logged_user = User.objects.get(id=request.GET.get("user_id"))

        if logged_user.role == "admin":
            history = CreditHistory.objects.select_related("user", "created_by").all().order_by("-id")
        elif logged_user.role == "reseller":
            users   = [logged_user] + list(logged_user.children.all())
            history = CreditHistory.objects.select_related("user", "created_by").filter(
                user__in=users
            ).order_by("-id")
        else:
            history = CreditHistory.objects.select_related("user", "created_by").filter(
                user=logged_user
            ).order_by("-id")

        data = [{
            "username"  : h.user.username,
            "credit"    : h.amount,
            "type"      : h.type,
            "remarks"   : h.remarks,
            "created_at": h.created_at.isoformat(),
        } for h in history]
        return Response(data)
    except Exception as e:
        print("CREDIT HISTORY ERROR:", e)
        return Response([])