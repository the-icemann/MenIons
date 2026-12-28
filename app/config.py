"""Settings, read only from environment variables (and a local .env file)."""

from datetime import date
from functools import lru_cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_API_BASE = {
    # TODO(kapso-docs): confirm the current API version in the base URL.
    "kapso": "https://api.kapso.ai/meta/whatsapp/v24.0",
    "meta": "https://graph.facebook.com/v24.0",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["development", "test", "production"] = "development"
    database_url: str = "postgresql+psycopg://menions:menions@localhost:5432/menions"
    public_base_url: str = "http://localhost:8000"

    whatsapp_provider: Literal["fake", "kapso", "meta"] = "fake"
    whatsapp_api_base: str = ""
    whatsapp_phone_number_id: str = ""
    kapso_api_key: str = ""
    meta_access_token: str = ""

    whatsapp_webhook_signature: Literal["none", "kapso", "meta"] = "none"
    kapso_webhook_secret: str = ""
    meta_app_secret: str = ""
    whatsapp_verify_token: str = ""

    # Phones (comma-separated) whose messages starting with "/" are admin commands, and who
    # get admin alerts on WhatsApp. Example: +256772000001,+256701000002
    admin_phones: str = ""
    # The business WhatsApp number in international digits (2567...), for click-to-chat links.
    whatsapp_display_number: str = ""
    # True while the bot answers on Kapso's sandbox number: new people are asked to save it as
    # "Menions services", and website sign-ups are activated by hand (app/signups.py).
    whatsapp_sandbox: bool = False
    # Shared with the website's sign-up function (Vercel): it sends this in X-Signup-Secret.
    # Empty: sign-ups are refused.
    signup_secret: str = ""
    # Kapso's page where sandbox test numbers are added (Sign-ups opens it beside the dashboard).
    kapso_sandbox_url: str = "https://app.kapso.ai/projects/83f2ad52-c706-4461-a936-73b4e8c6aed1/phone_numbers"
    # Where merchants send plan payments.
    momo_pay_number: str = ""
    momo_pay_name: str = ""
    # An approved template with one body parameter, used to reach someone outside the
    # 24-hour window. Empty: such messages are not sent and an admin alert is recorded.
    whatsapp_update_template: str = ""
    whatsapp_template_language: str = "en"
    # The specific templates Meta has approved (app/whatsapp/templates.py), comma-separated.
    # A message whose template isn't listed goes through whatsapp_update_template.
    whatsapp_templates: str = ""
    # Delivery and pickup photos are saved here.
    media_dir: str = "var/media"

    company_name: str = "Menions"
    company_tin: str = ""
    company_address: str = "Kampala, Uganda"
    company_phone: str = ""

    # --- Plan payments ---------------------------------------------------------------
    # manual: the merchant sends Mobile Money by hand and an admin approves with /approve.
    # pawapay: the merchant gets a PIN prompt on their phone; the plan starts the moment
    #          pawaPay confirms the payment. Manual stays available as a fallback.
    payments_provider: Literal["manual", "pawapay"] = "manual"
    pawapay_api_token: str = ""
    # Sandbox by default. Production: https://api.pawapay.io
    pawapay_api_base: str = "https://api.sandbox.pawapay.io"
    # Required with pawapay: a long random string added to the callback URL as ?k=... in
    # pawaPay's dashboard. Callbacks are never trusted on their own (we always re-check the
    # status with pawaPay); this keeps strangers from triggering checks and alerts.
    pawapay_callback_token: str = ""

    # --- EFRIS (URA e-receipts) ------------------------------------------------------
    # manual: admins issue the e-receipt on URA's portal and send /fdn REF FDN CODE.
    # fake:   made-up FDNs, for development only (refused in production).
    efris_provider: Literal["manual", "fake"] = "manual"
    # Admins are alerted when a sale has waited this long for its FDN. URA allows 24 hours.
    efris_alert_hours: int = 12

    # --- Privacy -----------------------------------------------------------------------
    # Delivery photos, customers' pins and directions, and raw WhatsApp messages are deleted
    # this many days after an order closes. Receipts are kept: they are financial records.
    data_retention_days: int = 90
    # Riders' exact check-in locations are kept this many days, then rounded to ~1 km.
    checkin_exact_days: int = 14
    # Who people contact about their data. Shown in the privacy notice.
    privacy_contact: str = ""

    # --- Rider shifts (Kampala hours) -----------------------------------------------------
    # Working day 07:00-21:00 split at 14:00 into a day and an evening shift. Outside it are
    # quiet hours.
    shift_day_start_hour: int = 7
    shift_change_hour: int = 14
    shift_day_end_hour: int = 21
    # The Monday the rotation starts: rotation group A rides the day shift for the first
    # fortnight, group B the evening shift, then they swap every 14 days.
    rotation_start: date = date(2026, 11, 30)
    # This long before a rostered shift the rider gets a message with the "I'm at the office" and
    # "I can't come" buttons (06:00 and 13:00), and can start it from then.
    shift_early_minutes: int = 60
    # The latest a rostered rider may collect the bike and start, after the shift's start:
    # 90 gives 08:30 for the day shift and 15:30 for the evening shift. Arriving after the start
    # counts as late; after the deadline the button no longer gives them the bike, the office is
    # told (no-show) and only an admin can still start it (/startshift).
    shift_collect_minutes: int = 90
    # A shift with no activity this long is closed, at the time of the last activity.
    shift_idle_hours: float = 2
    # No new job offers to a rostered rider this close to the end of their shift.
    shift_last_offer_minutes: int = 30
    # Riders on their own motorbike (Rider.own_bike, /rider ownbike). Off: every rider works on a
    # company bike, which we can account for (handovers, GPS, Spiro); own-bike riders get no jobs
    # and applicants aren't asked for a plate. Turn on to let the office allow own bikes again.
    own_bikes_allowed: bool = False
    # The most jobs a rider may hold at once (accepted and not finished). The office can give more.
    max_jobs_per_rider: int = 3
    # Jobs that aren't moving: minutes before the office is told (0: never). Waiting for a rider,
    # accepted but not collected, collected but not delivered.
    job_unaccepted_minutes: int = 15
    job_pickup_minutes: int = 45
    job_delivery_minutes: int = 90
    # During a shift, a new location link is sent this often (a link reads the location once, when
    # it's opened). Not while the rider has a job in progress. 0 turns it off.
    shift_location_minutes: int = 120
    # The office's pin, "latitude,longitude" as Google Maps copies it. A rider who starts a shift
    # on a company bike must check in within OFFICE_RADIUS_M of it. Empty: not compared.
    office_location: str = ""
    office_radius_m: int = 300
    # Deliveries and shops must be in Kampala's five divisions (app/service_area.py). A location up
    # to this far outside the boundary waits for an owner or admin to decide; further is refused.
    service_area_edge_m: int = 2000
    # Spiro's number for reporting a stolen bike and having it located or locked. Shown in the
    # "bike possibly missing" alert.
    spiro_emergency_phone: str = ""
    # soft: riders are asked to check in (GPS link) but get offers anyway.
    # strict: no new offers until they've checked in (or an admin waived it for the day).
    checkin_mode: Literal["soft", "strict"] = "soft"

    # --- Web dashboard (/admin) ---------------------------------------------------------
    # Google addresses allowed in (comma-separated). Each also sets up an authenticator app
    # on first sign-in. Empty: nobody can sign in.
    admin_emails: str = ""
    # Of those, who may do everything: turn down shops and riders, refunds, confirm payments, the
    # Kapso inbox (which can send messages). Everyone else in ADMIN_EMAILS is an admin: they may
    # approve shops and riders, and only read everything else (chats read-only, from Kapso).
    # Owners are let in even if not repeated in ADMIN_EMAILS. Empty: every admin is an owner.
    owner_emails: str = ""
    # From Google Cloud Console -> APIs & Services -> Credentials -> OAuth client ID (Web).
    # Authorised redirect URI: <PUBLIC_BASE_URL>/admin/auth/callback
    google_client_id: str = ""
    google_client_secret: str = ""

    @property
    def office_pin(self) -> tuple[float, float] | None:
        if not self.office_location.strip():
            return None
        lat, lng = (float(part) for part in self.office_location.split(","))
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValueError("out of range")
        return lat, lng

    @property
    def approved_templates(self) -> frozenset[str]:
        return frozenset(name.strip() for name in self.whatsapp_templates.split(",") if name.strip())

    @property
    def admin_phone_list(self) -> list[str]:
        from app.phones import InvalidPhone, normalize_wa_id

        phones = []
        for raw in self.admin_phones.split(","):
            if raw.strip():
                try:
                    phones.append(normalize_wa_id(raw.strip()))
                except InvalidPhone:
                    pass
        return phones

    @property
    def admin_email_list(self) -> list[str]:
        """Everyone allowed into the dashboard: ADMIN_EMAILS plus OWNER_EMAILS."""
        listed = [e.strip().lower() for e in self.admin_emails.split(",") if e.strip()]
        return list(dict.fromkeys(listed + self.owner_email_list))

    @property
    def owner_email_list(self) -> list[str]:
        return [e.strip().lower() for e in self.owner_emails.split(",") if e.strip()]

    @property
    def api_base(self) -> str:
        return (self.whatsapp_api_base or DEFAULT_API_BASE.get(self.whatsapp_provider, "")).rstrip("/")

    @field_validator("database_url")
    @classmethod
    def _use_psycopg(cls, url: str) -> str:
        """Hosts such as Railway hand out postgres:// or postgresql:// addresses; use the psycopg driver."""
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix):]
        return url

    @model_validator(mode="after")
    def _refuse_unsafe(self) -> "Settings":
        problems: list[str] = []
        if self.env == "production" and self.whatsapp_webhook_signature == "none":
            problems.append("WHATSAPP_WEBHOOK_SIGNATURE=none is not allowed when ENV=production")
        if self.whatsapp_webhook_signature == "meta" and not self.meta_app_secret:
            problems.append("WHATSAPP_WEBHOOK_SIGNATURE=meta needs META_APP_SECRET")
        if self.whatsapp_webhook_signature == "kapso" and not self.kapso_webhook_secret:
            problems.append("WHATSAPP_WEBHOOK_SIGNATURE=kapso needs KAPSO_WEBHOOK_SECRET")
        if self.whatsapp_provider == "kapso" and not self.kapso_api_key:
            problems.append("WHATSAPP_PROVIDER=kapso needs KAPSO_API_KEY")
        if self.whatsapp_provider == "meta" and not self.meta_access_token:
            problems.append("WHATSAPP_PROVIDER=meta needs META_ACCESS_TOKEN")
        if self.whatsapp_provider in ("kapso", "meta") and not self.whatsapp_phone_number_id:
            problems.append(f"WHATSAPP_PROVIDER={self.whatsapp_provider} needs WHATSAPP_PHONE_NUMBER_ID")
        if self.payments_provider == "pawapay" and not self.pawapay_api_token:
            problems.append("PAYMENTS_PROVIDER=pawapay needs PAWAPAY_API_TOKEN")
        if self.payments_provider == "pawapay" and len(self.pawapay_callback_token) < 16:
            problems.append("PAYMENTS_PROVIDER=pawapay needs PAWAPAY_CALLBACK_TOKEN (16+ random characters)")
        if self.env == "production" and self.efris_provider == "fake":
            problems.append("EFRIS_PROVIDER=fake is not allowed when ENV=production")
        if self.data_retention_days < 7:
            problems.append("DATA_RETENTION_DAYS must be at least 7")
        if not 0 <= self.shift_day_start_hour < self.shift_change_hour < self.shift_day_end_hour <= 24:
            problems.append("shift hours must satisfy SHIFT_DAY_START_HOUR < SHIFT_CHANGE_HOUR < SHIFT_DAY_END_HOUR")
        try:
            _ = self.office_pin
        except ValueError:
            problems.append('OFFICE_LOCATION must be "latitude,longitude", like 0.2986,32.5926')
        if self.max_jobs_per_rider < 1:
            problems.append("MAX_JOBS_PER_RIDER must be at least 1")
        if self.shift_idle_hours <= 0:
            problems.append("SHIFT_IDLE_HOURS must be more than 0")
        if bool(self.google_client_id) != bool(self.google_client_secret):
            problems.append("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET go together")
        if self.env == "production" and self.admin_email_list and not self.public_base_url.startswith("https://"):
            problems.append("the dashboard needs an https PUBLIC_BASE_URL in production")
        if problems:
            raise ValueError("; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
