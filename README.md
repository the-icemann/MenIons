# Men-Ions backend

The backend for Men-Ions, a WhatsApp-first boda delivery service for small businesses in
Kampala. Merchants book deliveries, customers share a location pin, and riders accept and
complete jobs, all on WhatsApp. This service owns all the logic. WhatsApp access goes through
Kapso using Meta's standard Cloud API format, and the provider can be swapped with settings only.

It has the data model, the order state machine, plans and drop accounting, hash-chained
receipts, the webhook receiver, the outbound WhatsApp client, and the WhatsApp bots that run the
service (milestone 2).

## The bots

Who answers is decided by the sender's phone: an active merchant, a pending merchant, a rider,
the customer of an open order, or anyone else.

| Who | What they can do |
| --- | --- |
| Anyone new (rider) | Apply to ride (*Ride with us*, or send *rider*): name, permit, NIN, where they live, a guarantor (name and phone), photos of permit, ID and LC1 letter, a selfie. See [Rider shifts and bikes](#rider-shifts-and-bikes) |
| Anyone new (shop) | Agree to the privacy notice and register a shop: name, owner, what they sell, daily volume, pickup pin and landmark. Then choose a plan |
| Pending merchant | Pay for the plan: a PIN prompt on their phone (`PAYMENTS_PROVIDER=pawapay`), or Mobile Money sent by hand with a reference and *I've paid*. See [Plan payments and EFRIS](#plan-payments-and-efris) |
| Merchant | Menu (opens by itself once paid): book a delivery, my orders, cancel an order, my plan, buy or renew, tax details (optional TIN), help. The customer is picked from recent customers, shared as a contact card (📎 → Contact), or typed |
| Customer | Shares the delivery location (that makes the order READY), adds directions, asks for status. Gets the 4-digit drop code and an arrival estimate (`app/eta.py`: straight-line distance, a road factor and boda speeds; a range, not live traffic) |
| Rider | Accepts the privacy notice once; taps *I'm at the office* to start their shift (GPS check-in link, *Not working* to undo) or *I can't come*; confirms the bike they take and hands it back with photos and battery level; accepts job offers (first tap wins), sends a pickup photo, then a delivery photo and the customer's code; taps *I've arrived* at the customer's (GPS); or reports a failed delivery (after arriving) and taps *Parcel at office* once it's back |
| Admin (`ADMIN_PHONES`) | Commands starting with `/`: approve hand payments, record EFRIS FDNs (`/fdn`, `/fiscal`), refunds, `/reconcile`, approve rider applications, bikes, the roster, `/shifts`, add riders (with permit and NIN), assign, reschedule, cancel, unlock, suspend, data requests (`/mydata`, `/forget`). Send `/help` |

**We only deliver.** The bots never ask about, collect or pass on money for the goods: payment
is between the merchant and the customer. (The cash-on-delivery columns, cash handovers and payouts
from milestone 1 are still in the database and `app/receipts.py`, unused by the bots; receipts
show no cash lines when no cash was collected.)

**Reaching the customer.** A customer has usually never written to us, so WhatsApp only allows
an approved template. The shop is asked once per customer whether they agreed to our
messages (`orders.customer_agreed_at`); without a yes we never write first. After booking, the merchant gets a click-to-chat link
(`https://wa.me/<WHATSAPP_DISPLAY_NUMBER>?text=MNI-0001`) to send the customer; when the
customer sends it, the 24-hour window opens and the bot asks for their location. If the
number isn't set, the merchant is told to have the customer send the order code.

**The 24-hour window.** Every message is queued while a webhook is handled and sent after the
commit (`app/messaging.py`). Outside the window it goes through `WHATSAPP_UPDATE_TEMPLATE` if
set; otherwise it is skipped and an `admin_alerts` row says what wasn't sent (courtesy notices
are skipped quietly).

## Plan payments and EFRIS

```
merchant picks a plan → "Pay from this phone" → PIN prompt (MTN or Airtel, through pawaPay)
pawaPay callback, or the worker's check a minute later → we ASK pawaPay for the status
  COMPLETED → plan starts, shop ACTIVE, menu opens (seconds after the PIN)
              + a fiscal_documents row: URA's e-receipt is owed
  FAILED    → the merchant is told why (no PIN, low balance, …) with Try again / Another number / Pay by hand
EFRIS: an admin issues it on URA's portal and sends /fdn REF FDN CODE   (EFRIS_PROVIDER=manual)
       → the plan receipt, with the FDN, goes to the merchant
```

- **Nothing waits for URA.** The plan starts when the money is in. URA allows 24 hours to upload
  a receipt when EFRIS can't be used at the moment of sale; admins are alerted after
  `EFRIS_ALERT_HOURS` (12) and the daily check flags anything older than 24 hours.
- **A callback never starts a plan by itself.** `/webhooks/pawapay` stores the callback, then asks
  pawaPay for the status (pawaPay's own advice) and checks the amount and currency.
- **Merchants need no EFRIS, TIN or VAT registration.** EFRIS is our duty as the seller. A
  VAT-registered shop can add its TIN (menu → Tax details) so it appears on the receipt.
- **Refunds** (`/refund REF reason`) go back through pawaPay; when the money is back the plan ends,
  the receipt is voided and, if an FDN was issued, an EFRIS credit note is owed (`/fdn REF-CN ...`).
  A second payment for an already-paid plan is flagged and refunded with `/refund REF extra reason`.
- **The daily check** (07:00, from the worker) sends admins yesterday's sales and anything that
  doesn't add up between pawaPay, plans, EFRIS and receipts. `/reconcile` runs it on demand.
- `PAYMENTS_PROVIDER=manual` keeps the old flow (send by hand, `/approve REF`). `/approve REF FDN CODE`
  still records the FDN at once if it's already issued.
- Hand payments can also be confirmed on the dashboard (owners only): **Approvals → Payments to
  confirm**, then on the shop's page **Confirm payment** (a new shop can be approved in the same
  click, after checking its photos) or **Payment not received**. Same effect as `/approve` and
  `/reject`; it appears in Activity.
- The pawaPay sandbox needs no real money: sign up at https://dashboard.sandbox.pawapay.io, set
  `PAYMENTS_PROVIDER=pawapay` and `PAWAPAY_API_TOKEN`, and point the deposit and refund callback URLs
  at `<PUBLIC_BASE_URL>/webhooks/pawapay?k=<PAWAPAY_CALLBACK_TOKEN>`.

## Plans (December 2026)

| Plan | Price (UGX) | Drops | Lasts | UGX a drop |
| --- | --- | --- | --- | --- |
| Daily Bronze / Silver / Gold | 7,000 / 9,000 / 11,000 | 3 / 5 / 7 | 24 hours | 2,333 / 1,800 / 1,571 |
| Weekly Bronze / Silver / Gold | 32,000 / 35,000 / 38,000 | 22 / 25 / 28 | 7 days | 1,455 / 1,400 / 1,357 |
| Monthly Bronze / Silver / Gold | 94,000 / 104,000 / 114,000 | 72 / 82 / 92 | 1 month | 1,306 / 1,268 / 1,239 |
| No-Expiry Bundle | 350,000 | 300 | until the drops run out | 1,167 |

Change them in `app/plans.py` (`CATALOGUE`); a test checks each step down is cheaper per drop. The
bundle's `plan_ends` is 31 Dec 2999 (`plans.NEVER`), shown everywhere as "no expiry". Shops on the
old single Monthly plan became Monthly Bronze (migration 0007). Recommended plan: Weekly Bronze for
1-2 deliveries a day, Weekly Gold for 3-5, Monthly Gold for 6+. Priority riders: Weekly Gold, every
Monthly tier and the bundle. The WhatsApp plan list holds 10 rows at most, and all 10 are used.

**Free trial** (`plans.TRIAL`, migration 0015): 2 free drops for 5 days, once per shop. A new shop
sees a *Try free* button above the plan list (it can't be a row: the list is full). Tapping it sets
`merchant.trial_at` and cancels any unpaid plan choice; the shop then waits for the same review as a
shop that paid (dashboard: "free trial"). Approving starts the 2 drops; turning it down refunds
nothing. It is never sold (`plans.PAID_PLANS`), so it makes no plan request, invoice or receipt.
Buying a plan during the trial starts it at once and ends the trial. Its reminders offer only
*Choose a plan*: one when both drops are used, one a day before the end, one when it has ended.

**After the trial**: the shop's first Weekly, Monthly or Bundle plan, bought during the trial or within 7
days of its end, comes with 3 extra drops on top (`plans.trial_extra_due`, `TRIAL_EXTRA_DROPS`,
`TRIAL_EXTRA_DAYS`); a Daily plan doesn't, and buying one first keeps the offer open. The shop keeps
the trial's end (`merchant.trial_ends`) and when it got the extra drops (`merchant.trial_extra_at`,
once ever), migration 0018: `plan_ends` is overwritten by the next plan. The reminders above carry the offer and its deadline. A
delivery that fails while the shop is on the trial gets its drop back at once (no office review: the
failure is marked reviewed, drop given back), so the shop gets a real second try.

**The person behind the shop** (`app/bots/shop_id.py`, migration 0019): registration ends by asking
whether the sender is the owner or represents them (then their name), the kind of ID (National ID or
passport/other), its number and a photo of it (`merchant.id_*`). Shops from before are asked from the
menu (*ID details*) and can still book; a pending one is asked before anything else. The number never
goes out on WhatsApp: the office sees it, and the photo, on the shop's dashboard page. It is in `/mydata`
and goes with `/forget` and the clean-up of shops turned down.

## Plan renewals and thank-you drops

- **Renewing early** (the same plan, with drops left) doesn't replace the current plan: the new one
  is paid now and starts when the current plan ends, or as soon as its drops run out. Unused drops
  never carry over. Switching to another plan starts it at once; the merchant is warned first that
  the old plan's unused drops expire. Only one renewal can wait at a time. A refunded renewal that
  hasn't started is simply dropped. Its receipt runs from when it starts.
- **Thank-you drops (the give-back).** Renewing any Monthly tier as any Monthly tier (early, or within 3 days of it
  ending) gives back part of last month's unused drops U: `R(U) = 32 × (1 − e^(−U/60))`, rounded down
  (`plans.thank_you_drops`). Each extra unused drop earns less, R never exceeds U, and U is capped at
  the old plan's drops: the most anyone gets is 22 (Bronze), 23 (Silver) or 25 (Gold). The bundle never
  ends, so it has none. They're usable only on the **Tuesday, Thursday and Friday of the new
  month's first week** (the first 7 Kampala days always hold one of each), opened in date order,
  front-loaded, at most 11 a day (e.g. 7 back: 3, 2, 2). Ones not used carry to the next of those days,
  and they're used before the paid drops. They expire after the last of the three and never roll over
  again. On the morning of each bonus day (from 07:00), while some remain, the merchant is told how many
  they can use today (with what carried over) and the next bonus day, or that today is the last.
  Tune with `GIVEBACK_MAX`, `GIVEBACK_TAU`, `GIVEBACK_DAILY_CAP`, `BONUS_WEEKDAYS`.

  | Unused | 2 | 10 | 20 | 30 | 53 | 72 | 92 |
  | --- | --- | --- | --- | --- | --- | --- | --- |
  | Given back | 1 | 4 | 9 | 12 | 18 | 22 | 25 |
- **Reminders** (`app/renewals.py`, from the worker), each once per plan period, with a *Renew now*
  button: drops running low (Daily: last drop, Weekly: 3, Monthly: 10, Bundle: 20), the plan ending soon (2 hours,
  1 day, 3 days before) and the plan having ended (only within 7 days). None once a renewal is waiting.
  Outside the 24-hour window they need `WHATSAPP_UPDATE_TEMPLATE`.

## Rider shifts and bikes

```
applicant sends "rider" → privacy, name, permit, NIN, home, guarantor, 4 photos → Submit
  admins get a review link (/a/<id>?k=..., the photos and numbers) → /rider approve PHONE (or reject)
office: /bike add EV-01 UFA123B SPIRO-ID, then /roster PHONE EV-01 A (and another rider on group B)
an hour before the shift → message with "I'm at the office" / "I can't come"
"I'm at the office" → shift starts (late minutes recorded), GPS check-in link, "Not working" to undo,
  then "Bike is fine" / "Report a problem" for the bike they take → job offers
every 2 hours, between jobs → a new location link; the office is told if it isn't opened
"Go off shift" → photos of the bike (2+) → battery % → handed back, shift ends
```

- **The day** runs 07:00-21:00 (Kampala), split at 14:00 into a day and an evening shift. Each bike
  has a group A and a group B rider; A rides days for the first fortnight from `ROTATION_START`,
  then they swap every 14 days. Riders not on the roster get no shifts.
- **Company bikes only:** every rider works on one of our bikes, which we can account for (handovers,
  bike photos, GPS check-ins, Spiro's tracker). There are no own motorbikes: applicants aren't asked
  for a plate and none is stored for a rider (a plate belongs to the bike, `bikes.plate`).
- **Starting.** Only a button starts a shift, never a plain message. Rostered riders get a message an
  hour before (06:00 and 13:00). *I'm at the office* starts the shift, until the **collection
  deadline**: 08:30 for the day shift, 15:30 for the evening shift. Arriving after 07:00 / 14:00 is
  recorded as late; after the deadline only `/startshift PHONE` can start it. *I can't come* tells the
  office at once and stops the reminders.
- **Nobody is asked twice.** A rider who has already worked that day (finished their shift, covered the
  other one, or changed group) gets no more messages to come and can't start again themselves. If that
  leaves a shift without a rider, the office is told.
- **Cover.** `/startshift PHONE BIKE` gives a bike and the shift running now to any rider. Whoever was
  rostered on it gets no more reminders.
- **Bike problems.** A rider can report one when taking the bike or any time during the shift. No new
  jobs go to that bike until they say it is safe to ride or the office sends `/bike fixed CODE`. The
  office can take a bike out of use with `/bike repair CODE what's wrong`.
- **Check-in.** Every shift start sends a one-time link (`/c/<token>`, valid 3 hours) that reads the
  phone's GPS once. `CHECKIN_MODE=soft` (default) only asks; `strict` holds back new job offers until
  the rider has checked in. With `OFFICE_LOCATION` set, a rider starting on a company bike must check in
  within `OFFICE_RADIUS_M` of it to get jobs, in either mode. During the shift a new link is sent every
  `SHIFT_LOCATION_MINUTES`, never while the rider carries a job. A link reads the location once, when the
  rider opens it: it is not live tracking. `/checkin waive PHONE` excuses a rider for the day. Browsers only share
  location with HTTPS pages, so `PUBLIC_BASE_URL` must be https.
- **When the bike is still out** at the start of the next shift (the previous rider is on leeway, or
  never handed it back), the incoming rider's shift starts on time but **on hold**: no job offers. The
  moment the bike is handed back (by the rider, or `/bike back`), they're told and asked to check it;
  offers start once they have. Their collection deadline is 90 min after the bike was back (none while
  it's out), and lateness counts from then too.
- **Jobs that change hands.** A rider holds at most `MAX_JOBS_PER_RIDER` jobs (the office can give more).
  Before collecting, they can tap *Can't do it* and give a reason: the job is offered to the others, not to
  them again. The office can move a job at any stage with `/assign MNI-0001 PHONE`. If it was already
  collected, the new rider is told who has the parcel (`orders.collect_from`) and photographs it on taking
  it over; add the word `office` when the parcel is there. `/reschedule` puts a job back in the queue, and
  `/cancel` works at any stage for the office (the shop's drop stays used once we carried the parcel).
  Removing a rider releases their jobs.
- **Jobs that don't move** (`app/jobs.py`, every 30 s): no rider after `JOB_UNACCEPTED_MINUTES` (offered
  again), not collected after `JOB_PICKUP_MINUTES`, not delivered after `JOB_DELIVERY_MINUTES`. The rider
  is asked and the office told, then again every hour during the working day.
- **Parcel photos.** At pickup a rider sends 2 to 5 photos before the job counts as collected; at delivery
  at least one. Each records who took it and when, and shows on the delivery's dashboard page.
- **After each delivery** the customer confirms, the rider is offered the waiting job nearest to where
  they delivered, until the last 30 minutes of their shift; then they're told to bring the bike back.
  A delivery finished after the shift ended tells them the time the bike is due back.
- **Offers** go only to riders on shift who may take work: a bike they have checked over that isn't out
  for repair (or their own, if allowed), checked in (strict mode), and not in the last 30 minutes of a
  rostered shift. A Weekly Gold, Monthly or bundle merchant's priority riders come first when
  they're on shift (with the rotation, often they aren't).
- **The worker watches** every 30 s: the message an hour before a rostered shift, a last call to the
  rider 30 min before the collection deadline, a no-show alert to admins at the deadline, a check-in
  reminder after 5 min, closing shifts idle for 2 hours (a rostered shift only after its scheduled
  end: waiting at the office is work) or left open after 21:00 (at the last activity, not the clock), and a nudge to hand the bike back
  15 min after the shift ended. A bike can still be handed back after its shift was closed.
- **A bike not handed back.** A bike is with the rider of its latest shift until it is handed back
  (by the rider on WhatsApp, or by the office with `/bike back EV-01 [battery%]`). It is due back 15 min
  after the shift's end (14:15, 21:15), or when the office ended the shift. A rider **still delivering**
  then gets leeway: they're told to finish and bring the bike back within **1 hour of the customer's
  code** (or of the delivery failing), and the alerts wait, for at most 2 hours past the shift's end.
  From the deadline: the rider is told and admins informed; +15 min admins are told to call the rider
  and their guarantor; +45 min admins get **"possibly missing"** with everything Spiro and the police
  need: name, NIN, permit, home, guarantor, last check-in location, the application's photos, and
  "call Spiro on `SPIRO_EMERGENCY_PHONE` to lock bike `<Spiro ID>`". The next rider starting on a bike
  that was never handed back is told, and so is the office. `/bikes` shows who has each bike now.
  Spiro bikes have GPS and can be locked remotely by Spiro; there is no public API, so for now this is a
  phone call (see [Spiro](#spiro)).
- **The trail.** `rider_events` is append-only (a database trigger): every shift start and end, check-in,
  bike receive and return, reminder, no-show, application and roster change, with ids only. It is
  what the admin dashboard will read.
- **Admin commands:** `/applications`, `/rider approve|reject`, `/bike remove`,
  `/bikes` (who has each bike), `/bike add CODE PLATE SPIRO-ID`, `/bike back CODE [battery%]`,
  `/roster` (today and the next swap), `/roster PHONE BIKE A|B`, `/roster PHONE off`,
  `/shifts [yesterday|DATE]` (hours, lateness, check-in, deliveries, bike handovers, no-shows),
  `/checkin waive PHONE`, `/startshift PHONE [BIKE]`, `/endshift PHONE`, `/bike repair|fixed CODE`.

### Spiro

Spiro's bikes and batteries carry GPS, and Spiro's command centre can locate, time-fence and lock a bike.
Ask Spiro for: fleet dashboard access; a time-fence putting the bikes to sleep overnight (e.g. 21:30-06:30);
swaps charged only to the company wallet; their 24-hour number for a stolen bike (`SPIRO_EMERGENCY_PHONE`);
and whether fleet owners get an API or webhooks. With an API, `/locate` and `/lock` commands and automatic
swap logging can be added behind a small connector, the way pawaPay plugs in.

## Failed deliveries: arrival, the way back, the review

`app/parcels.py`, migration 0016. So a dispute can be settled from the record.

- **Arrival.** Out for delivery, the rider's job card has *I've arrived*: a one-time GPS link (the
  shift check-in page) read against the customer's pin. The office sees it on the dashboard only
  (overview, "Riders arrived today"; no WhatsApp). More than 150 m off (plus the phone's own GPS
  error, up to 500 m) is flagged "Rider far from the customer". *Couldn't deliver* needs an arrival
  check-in made since the rider last collected the parcel (`orders.arrival`); a far one is allowed
  but flagged. When the rider can't check in at all (no GPS, dead phone): `/notdelivered MNI-0001 [reason]`.
- **The way back** (`orders.parcel_return`): with the rider → the rider taps *Parcel at office*
  (GPS against `OFFICE_LOCATION`) → the office presses *Received* on the order page → *Re-deliver*
  (riders collect it at the office), *Shop collects it here* or *We take it back* (the shop is told
  on WhatsApp) → *Back with the shop*. Still with the rider 2 hours after failing: a dashboard alert,
  hourly in working hours, and the rider is reminded once. Approvals lists every failed delivery
  not yet reviewed or not yet back with the shop.
- **The review** (`orders.failure_review`), once per failure: *Approve: give the drop back* (it goes
  back to the plan it came from, if that plan is still running) or *Keep the drop used* with a reason.
  The shop is told either way. A re-delivery uses a drop only if the order no longer holds one, so it
  is free when the drop was kept, and refused if the shop has no drop left.

## Shop review

A new shop sends 1–3 photos of what it sells during sign-up, then pays. The plan is **held**
(`merchants.held_request_id`) until an admin reviews the shop on the dashboard: approving starts the plan
from that moment (`app/merchants.py approve`); turning it down (`reject`, with a reason the shop is told)
refunds the payment through pawaPay, or records a refund already sent by hand. A shop that has been
reviewed before (ACTIVE) starts at once when it renews. Photos of a turned-down shop are deleted
`DATA_RETENTION_DAYS` after the review, and on `/forget`.

A shop that registered but stopped before choosing a plan or the free trial (`merchants.not_chosen`)
is listed on Approvals under "Registered, no plan chosen yet" and counted by the notifications from the
moment it registers. On its page the office can start its free trial for it (`approve_on_trial`: the same
as the shop tapping Try free and being approved; any plan it chose but never paid is dropped) or, as an
owner, turn it down (nothing to refund). Neither is allowed while a payment of the shop's is under way.

## Admin dashboard

`<PUBLIC_BASE_URL>/admin` (`app/dashboard/`). Sign-in is Google (the address must be in `ADMIN_EMAILS`,
verified by Google, or in `OWNER_EMAILS`) followed by a 6-digit code from an authenticator app, set up with a QR code on the
first sign-in. Sessions are stored in `admin_sessions` (only a SHA-256 of the cookie), end after 12 hours
or 2 hours idle, and after 5 wrong codes; every form carries a CSRF token. Lost phone:
`python -m app.dashboard reset-2fa someone@example.com`. With `ENV=development` and no Google client,
the login page offers a typed address instead (the code is still required).

**Owners and staff.** `OWNER_EMAILS` may take decisions (approve or turn down shops and riders, which
refunds, and connect the Kapso inbox); everyone else in `ADMIN_EMAILS` sees every page but the decision
forms are hidden and refused (403, recorded and reported). With `OWNER_EMAILS` empty every admin is an
owner.

**Activity and alerts** (`app/dashboard/activity.py`, `/admin/activity`). `admin_events` records sign-ins,
refused addresses, wrong codes, lock-outs, authenticator set-ups and resets, sign-outs and every decision,
with the IP and browser; kept 365 days. Registrations (shops, rider applications) are read from their own
tables. Sign-ins and warnings go to `ADMIN_PHONES` on WhatsApp; the same warning about the same address at
most once per 30 minutes. On Railway the real address comes from the proxy (`scripts/start-railway.sh` trusts it).

Pages: overview (waiting approvals, shops, riders on shift, money collected today / 7 days / month / all
time, a 30-day chart, alerts); approvals (paid shops waiting for review, rider applications); merchants
(plan history, drops and thank-you drops, payments, refunds, every receipt, deliveries, pickup pin, product
photos); riders (shifts with start, check-in, lateness, end and deliveries, a map of GPS check-ins, the
activity trail, bike checks with photos); deliveries (search by order or customer phone; each with its
parcel photos, who had it, and everything that happened); the live map (riders on shift at their last check-in, shop pins); payments; receipts;
conversations (Kapso's inbox embedded, plus the step each chat is on). Actions taken there are recorded
with the admin's email. Money collected = completed pawaPay deposits + approved hand payments; net
subtracts completed refunds. `TODO(kapso-docs)`: the inbox-embed response shape (an address can also be
pasted).

## Privacy

- **Notice:** `GET /privacy` (from `app/templates/privacy.html`), including the bikes' GPS trackers
  (held by Spiro) and website sign-ups. Before anything is asked, shops (*Register my shop*) and
  rider applicants (*Ride with us*) are shown the terms in full (`app/bots/terms.py`: how it works,
  what we keep and why, who sees it, what we may do, what they agree to, retention, rights) and tap
  *I agree*; a rider the office adds with `/rider add` agrees before their first shift (an applicant already agreed when applying); customers get the link in the
  first message about their parcel. `merchants.privacy_accepted_at` and `riders.privacy_accepted_at`
  record when. Keep `app/bots/terms.py`, the notice and the website's terms in step.
- **One copy:** approving a rider moves the permit, NIN, home area and guarantor from the
  application to the rider record; the application keeps only who applied, the decision and the photos.
- **Clean-up:** daily, the worker deletes customers' pins, directions, rider notes and parcel photos
  of orders closed more than `DATA_RETENTION_DAYS` (90) ago, and blanks stored raw messages, alert
  details and conversation state of the same age. Receipts and payment records are kept.
  Riders' exact check-in locations are rounded to about 1 km after `CHECKIN_EXACT_DAYS` (14), and
  turned-down rider applications (with their ID photos) are deleted after `DATA_RETENTION_DAYS`.
- **Requests:** `/mydata PHONE` lists what we hold (website sign-ups included); `/forget PHONE` deletes it (refused while a
  delivery is in progress). Receipts are sealed and kept, as financial records.

## Testing with one phone

The Kapso sandbox talks to one registered phone. Put that phone in
`ADMIN_PHONES` and use `/as merchant`, `/as rider`, `/as customer`, `/as unknown` and `/as auto`
to choose which bot answers your normal messages. `/as` is refused when `ENV=production`.
A full run on one phone:

1. Send `hi` and register a shop, choose a plan. With `PAYMENTS_PROVIDER=manual` tap *I've paid*; with
   the pawaPay sandbox tap *Pay from this phone* (the sandbox completes it without a PIN).
2. Manual: `/pending`, then `/approve <REF> TEST-FDN TEST-CODE`. pawaPay: the plan starts by itself;
   then `/fdn <REF> TEST-FDN TEST-CODE` for the receipt.
3. `/rider add <your number> DL1234567 CM90001234ABCD UFA123B Your Name`, then `/as rider`, tap
   *I agree*, then *Go on shift*.
4. `/as merchant`, `menu`, book a delivery with your own number as the customer.
5. `/as customer`, send anything, share a location. You get the drop code; the rider bot gets a job offer.
6. `/as rider`: accept, *Picked up*, photo, *Delivered*, photo, type the code.

## Setup

You need Docker with the Compose plugin.

```bash
cp .env.example .env                                # the defaults work for local development
docker compose up -d --build                        # starts db, api (http://localhost:8000) and worker
docker compose run --rm api alembic upgrade head    # creates all tables
curl localhost:8000/healthz                         # {"status":"ok","database":"ok"}
```

If port 5432 or 8000 is taken on your machine, set `DB_PORT` or `API_PORT` in your shell (or in
`.env`) before `docker compose up`.

## Deploying (Railway)

`railway.toml` builds the `Dockerfile` (production requirements only), runs `alembic upgrade head`
as the pre-deploy command and starts `scripts/start-railway.sh`, which runs the API and the worker
in one service so both can reach the photo volume (`MEDIA_DIR=/data/media`, volume mounted at
`/data`, `RAILWAY_RUN_UID=0` so the non-root user can write to it). If either process exits the
script stops the other and exits, and Railway restarts the service. `DATABASE_URL` can be Railway's
`postgresql://` address; settings switch it to the psycopg driver. Step-by-step: `LAUNCH-STEPS.txt`,
Part 9.

## Tests

```bash
docker compose run --rm api pytest
docker compose run --rm api ruff check .
```

Tests run against a real Postgres. They create a separate database (`menions_test`), build it
from the migration at the start of every run, and roll each test back. They always use the fake
WhatsApp provider, so no test can send a message.

## Environment variables

Configuration comes only from the environment. `.env.example` lists everything; `.env` is
git-ignored.

| Variable | What it is |
| --- | --- |
| `ENV` | `development`, `test` or `production` |
| `DATABASE_URL` | PostgreSQL URL, `postgresql+psycopg://user:pass@host:5432/db` |
| `PUBLIC_BASE_URL` | Public address of this service, used in receipt links. On the sandbox, the tunnel address |
| `WHATSAPP_PROVIDER` | `fake` (default, sends nothing), `kapso` or `meta` |
| `WHATSAPP_API_BASE` | Override the provider's base URL. Empty uses the default for the provider |
| `WHATSAPP_PHONE_NUMBER_ID` | The WhatsApp phone number id to send from |
| `KAPSO_API_KEY` | Sent as `X-API-Key` when the provider is `kapso` |
| `META_ACCESS_TOKEN` | Sent as `Authorization: Bearer ...` when the provider is `meta` |
| `WHATSAPP_WEBHOOK_SIGNATURE` | `none` (development only), `kapso` or `meta` |
| `KAPSO_WEBHOOK_SECRET` | Secret for `kapso` signatures |
| `META_APP_SECRET` | Secret for `meta` signatures |
| `WHATSAPP_VERIFY_TOKEN` | The token for Meta's webhook verification handshake |
| `COMPANY_NAME`, `COMPANY_TIN`, `COMPANY_ADDRESS`, `COMPANY_PHONE` | Printed on every receipt |
| `ADMIN_PHONES` | Comma-separated phones that can use `/` commands and get alerts on WhatsApp |
| `WHATSAPP_DISPLAY_NUMBER` | The business number as digits (`2567...`), for click-to-chat links |
| `MOMO_PAY_NUMBER`, `MOMO_PAY_NAME` | Where merchants pay for plans |
| `WHATSAPP_SANDBOX` | `true` while on Kapso's sandbox: the welcome asks people to save the number as *Menions services* |
| `SIGNUP_SECRET` | Shared with the website's sign-up function (header `X-Signup-Secret`); empty refuses sign-ups |
| `WHATSAPP_UPDATE_TEMPLATE`, `WHATSAPP_TEMPLATE_LANGUAGE` | Approved template with one body parameter, for messages outside the 24-hour window |
| `WHATSAPP_TEMPLATES` | The specific templates Meta has approved, comma-separated (wording in `app/whatsapp/templates.py`). Others use `WHATSAPP_UPDATE_TEMPLATE` |
| `MEDIA_DIR` | Where pickup and delivery photos are saved (default `var/media`) |
| `PAYMENTS_PROVIDER` | `manual` (default: Mobile Money by hand, `/approve`) or `pawapay` (PIN prompt) |
| `PAWAPAY_API_TOKEN`, `PAWAPAY_API_BASE` | pawaPay API token and base URL (sandbox by default; production `https://api.pawapay.io`) |
| `PAWAPAY_CALLBACK_TOKEN` | Required with `pawapay` (16+ random characters); the callback URL ends in `?k=<token>` |
| `EFRIS_PROVIDER` | `manual` (default: `/fdn` from admins) or `fake` (development only) |
| `EFRIS_ALERT_HOURS` | Alert admins when an FDN has waited this long (default 12; URA allows 24) |
| `DATA_RETENTION_DAYS` | Days after an order closes before its personal data is deleted (default 90, minimum 7) |
| `PRIVACY_CONTACT` | Contact shown in the privacy notice (defaults to `COMPANY_PHONE`) |
| `CHECKIN_EXACT_DAYS` | Days riders' exact check-in locations are kept before rounding to ~1 km (default 14) |
| `SHIFT_DAY_START_HOUR`, `SHIFT_CHANGE_HOUR`, `SHIFT_DAY_END_HOUR` | The working day and its split, Kampala hours (default 7, 14, 21) |
| `ROTATION_START` | The Monday group A starts a fortnight of day shifts (default 2026-11-30) |
| `SHIFT_EARLY_MINUTES` | Riders get the *I'm at the office* message, and can start, this long before a rostered shift (default 60: 06:00 and 13:00) |
| `SHIFT_COLLECT_MINUTES` | The latest to collect the bike, after the shift's start (default 90: 08:30 and 15:30) |
| `SHIFT_IDLE_HOURS` | Close a shift after this long without activity (default 2) |
| `SHIFT_LAST_OFFER_MINUTES` | No new offers this close to the end of a rostered shift (default 30) |
| `MAX_JOBS_PER_RIDER` | The most jobs a rider may hold at once (default 3) |
| `JOB_UNACCEPTED_MINUTES`, `JOB_PICKUP_MINUTES`, `JOB_DELIVERY_MINUTES` | When the office is told a job isn't moving (default 15, 45, 90; 0: never) |
| `SHIFT_LOCATION_MINUTES` | During a shift, ask for the rider's location this often (default 120, 0: never) |
| `OFFICE_LOCATION`, `OFFICE_RADIUS_M` | The office's pin as `latitude,longitude`, and how near riders must be to check in (default empty: not compared; 300 m) |
| `SERVICE_AREA_EDGE_M` | Deliveries and shops must be in Kampala's five divisions or along Entebbe Road to Kajjansi (`app/data/service_area.geojson`). A location up to this far outside waits for an owner or admin (dashboard → Approvals); further is refused and the drop given back (default 2000 m) |
| `SPIRO_EMERGENCY_PHONE` | Spiro's number for a stolen bike, shown in the "possibly missing" alert |
| `CHECKIN_MODE` | `soft` (default: ask) or `strict` (no new offers until checked in) |
| `ADMIN_EMAILS` | Google addresses allowed into the dashboard (comma-separated) |
| `OWNER_EMAILS` | Of those, who may take decisions; the rest are view-only. Empty: all admins are owners |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google OAuth client (Web); redirect URI `<PUBLIC_BASE_URL>/admin/auth/callback` |

The app refuses to start when:

- `ENV=production` and `WHATSAPP_WEBHOOK_SIGNATURE=none`;
- a provider or signature mode is chosen without its secret, or without a phone number id;
- `PAYMENTS_PROVIDER=pawapay` without `PAWAPAY_API_TOKEN`, or without a `PAWAPAY_CALLBACK_TOKEN` of 16+ characters;
- `ENV=production` and `EFRIS_PROVIDER=fake`.

## Switching WhatsApp provider

Only settings change. No code does.

| | Kapso | Meta directly |
| --- | --- | --- |
| `WHATSAPP_PROVIDER` | `kapso` | `meta` |
| Base URL (default) | `https://api.kapso.ai/meta/whatsapp/v24.0` | `https://graph.facebook.com/v24.0` |
| Credential | `KAPSO_API_KEY` | `META_ACCESS_TOKEN` |
| `WHATSAPP_WEBHOOK_SIGNATURE` | `kapso` + `KAPSO_WEBHOOK_SECRET` | `meta` + `META_APP_SECRET` |

Any other Cloud API-compatible provider (360dialog, for example) works by setting
`WHATSAPP_API_BASE` to its base URL, provided it uses one of the two auth headers above. A
provider with a different auth header needs one more branch in `app/whatsapp/__init__.py`.

## Exposing the webhook locally

Kapso has to reach your machine over HTTPS. Use either tunnel:

```bash
cloudflared tunnel --url http://localhost:8000     # prints https://<random>.trycloudflare.com
# or
ngrok http 8000                                    # prints https://<random>.ngrok-free.app
```

Then in the Kapso dashboard:

1. Set the webhook URL to `https://<tunnel-host>/webhooks/whatsapp`.
2. Choose the payload format. On a real number use the **Meta format**. The Kapso **sandbox
   refuses Meta-format webhooks**, so there use **Kapso's own format, payload v2**, with the
   `whatsapp.message.*` events. The backend reads both and tells them apart by shape.
3. Copy the webhook secret into `KAPSO_WEBHOOK_SECRET`, set `WHATSAPP_WEBHOOK_SIGNATURE=kapso`,
   and restart: `docker compose up -d`.
4. If the dashboard asks for a verify token, use the value of `WHATSAPP_VERIFY_TOKEN`.

Send a WhatsApp message to the number, then check it arrived:

```bash
docker compose exec db psql -U menions -d menions \
  -c "select id, provider_message_id, kind, processed, error from webhook_events order by id desc limit 5"
```

A 401 in `docker compose logs api` means the signature didn't verify; see the first item below.

## Unconfirmed Kapso details: `TODO(kapso-docs)`

Each is marked in the code and isolated to one place.

| Where | What to confirm |
| --- | --- |
| `app/whatsapp/signatures.py` | Which signature header and algorithm Kapso uses on **Meta-format forwarded** webhooks. For Kapso's own format, `X-Webhook-Signature` (hex HMAC-SHA256 of the raw body) is **confirmed** on the sandbox. If Meta-format forwarding relays Meta's `X-Hub-Signature-256` instead, set `WHATSAPP_WEBHOOK_SIGNATURE=meta` |
| `app/config.py` | The API version in the base URL (`v24.0`). Kapso's SDK docs also show `https://app.kapso.ai/api/meta/` as a base; set `WHATSAPP_API_BASE` if the default is wrong |
| `app/cloud_api_adapter.py` | That Meta-format forwarding delivers Meta's payload unwrapped. The fixtures in `tests/fixtures/` follow Meta's documented examples; replace them with payloads captured from the Kapso sandbox |
| `app/whatsapp/cloud_api.py` | Media download: tries Kapso's `message.kapso.media_url` first, then `GET /{media_id}?phone_number_id=…` (Kapso's documented lookup; the old call left `phone_number_id` out, so every photo failed). Not yet seen working with a real photo: send one and open it on the dashboard |

Also open:

- `TODO(efris-api)` in `app/efris.py`: a provider for URA's system-to-system API or an accredited
  integrator. Until then admins issue each e-receipt on URA's portal and send `/fdn`.
- `TODO(pawapay-docs)` in `app/payments/pawapay.py`: the refund request and status shapes are
  assumed to mirror deposits. Deposits, status checks and provider prediction follow pawaPay's v2
  docs. Check a refund in the sandbox before the first real one.

## How the pieces fit

| File | Job |
| --- | --- |
| `app/orders.py` | `create_order()` and `transition()`: the only ways to set an order's status |
| `app/plans.py` | Plan catalogue, drop accounting, plan purchase requests, `approve_plan_request()`, early renewals (`start_or_queue()`, `roll_over()`) and thank-you drops |
| `app/renewals.py` | Starting renewals paid early, and the reminders to renew |
| `app/billing.py` | Plan payments end to end: pawaPay deposits, EFRIS documents (`record_fdn()`), refunds, `reconcile()` and the daily summary |
| `app/payments/` | The gateway protocol, the pawaPay v2 client, the `/webhooks/pawapay` callback, and a fake for tests |
| `app/efris.py` | EFRIS providers: `manual` (admins type the FDN) and `fake`; where a URA or integrator connection plugs in |
| `app/privacy.py` | The `/privacy` page, the data clean-up, `/mydata` and `/forget` |
| `app/shifts.py` | The roster and rotation, starting and ending shifts, check-ins, bike returns and receives, the worker's `watch()`, the `rider_events` trail |
| `app/checkin.py` | `GET/POST /c/<token>`: the GPS check-in page |
| `app/riders.py` | Rider applications, approval, and the admin review page `/a/<id>` |
| `app/worker.py` | `python -m app.worker`: payment checks, EFRIS retries and alerts, the shift watch every 30 s; the daily check and clean-up |
| `app/receipts.py` | `issue_receipt()`, the hash chain, cash handovers, payouts, the receipt page |
| `app/webhooks.py` | `POST /webhooks/whatsapp`: verify, store, de-duplicate, normalize, route |
| `app/cloud_api_adapter.py`, `app/events.py` | Cloud API payload to normalized events |
| `app/kapso_adapter.py` | Kapso's own webhook format (v2) to the same events. Inbound messages reuse the Cloud API message reader; `kapso.direction` decides message vs status, because Kapso marks inbound messages `status: delivered` |
| `app/router.py` | Phone to role to bot, admin commands, `/as`, and `in_free_window()` |
| `app/bots/` | The bots: `merchant.py` (onboarding, plans, booking), `apply.py` (rider applications), `customer.py`, `rider.py`, `admin.py`, and `effects.py`, which turns the state machine's side effects into messages |
| `app/messaging.py` | The outbox, sending after commit, the 24-hour window and templates, saving photos |
| `app/whatsapp/` | Provider protocol, the one Cloud API client, signature verifiers, the fake |

Three rules the bots follow:

1. **`transition()` never commits and never sends.** The caller commits, then performs the
   returned side effects (`notify_*`, `send_receipt`).
2. **After `DropCodeRejected`, commit; do not roll back.** The wrong attempt is recorded in the
   same transaction. Rolling back would erase the count and let a 4-digit code be guessed.
3. **Receipts are never edited.** A correction is `void_receipt()`, which issues a new receipt.

## Assumptions

Where the brief was ambiguous or silent, this is what was chosen.

**Additions to the brief's schema**

- **`admin_alerts` table.** The brief asks for `admin_alert` records for a failed message status
  and for a cash difference. Neither belongs to an order, so they can't live in `order_events`.
  All alerts go in this one table, including the drop-code lock.
- **`order_events.kind`.** `transition` rows are status changes. `drop_code_wrong` and
  `drop_code_reset` rows count wrong codes; they are not status changes.
- **`webhook_events.kind`** (`message`, `status`, `payment`, `unknown`).
- **`deposits`, `refunds`, `fiscal_documents`** (migration 0002). A plan request can have several
  deposit attempts; the one that paid is named in `approved_by` as `pawapay:<deposit id>`. A
  plan_purchase receipt is issued only once its FDN is known, so the CHECK that every plan receipt
  carries an FDN still holds. Plans approved before 0002 are backfilled as ISSUED.
- **Admin identities are text** (`approved_by`, `paid_by`, `dispatcher_id`, admin `actor_id`).
  There is no admin table: admins are the phones in `ADMIN_PHONES`.
- **`order_events` is append-only by trigger**, like `receipts`.
- **`cod_payouts.momo_reference` is unique**, so one transfer can't be recorded twice.

**Receipts**

- **Receipt numbers do not come from a Postgres sequence.** A sequence leaves a gap whenever a
  transaction rolls back, and the brief requires no gaps. The next number is read from the last
  receipt while holding the same advisory lock that protects the hash chain. Order codes
  (`MNI-0001`) and MoMo references do use sequences; gaps there are harmless.
- The stored snapshot includes the company details, recipient, linked record and EFRIS numbers,
  so the hash covers all of them.
- A `void` receipt carries the same link as the receipt it voids. A receipt can be voided once;
  a void can't be voided.
- `amount_ugx` is empty on booking confirmations and failed-delivery notices, and on delivery
  receipts with no cash.
- Receipts are issued inside `transition()`, in the same transaction as the status change, so a
  delivery can't exist without its receipts. Sending them is a returned side effect.
- Rider pay has no table of its own: the receipt is the record.

**Orders**

- Only the listed actors may make each move. A customer sets `READY`; an admin can't do it for
  them yet.
- A rider can pick up, deliver or fail only an order assigned to them.
- The third wrong drop code locks the order. Even the right code is then refused until an admin
  calls `reset_drop_code_attempts()`.
- Cash collected is taken to be the order's `cod_ugx`; there is no separate "amount collected".
- A cancelled order's drop goes back only to the plan it came from. If that plan has ended or
  been replaced, the drop expired with it.
- Rescheduling a failed order clears its rider, so any rider can take it.
- Booking also requires `merchants.active` to be true.

**Plans**

- Every plan runs a full period from the moment it is approved, never to midnight: a daily plan
  for 24 hours (bought 18:30, it ends 18:30 the next day, so evening drops can be booked next
  morning), a weekly plan for 7 days, a monthly plan to the same time next month.
- "1 calendar month" means the same day and time next month, clamped to the month's last day
  (bought 31 January, ends 28 February).
- A plan starts when the admin approves the request, not when the merchant claims payment.
- Approving a request does not un-suspend a `SUSPENDED` merchant.

**Cash handovers**

- The dispatcher records the amount first, then the rider confirms. The dispatcher can re-record
  to fix a typo until the rider confirms. After that, corrections are made by voiding.
- Expected cash is fixed when the dispatcher records it. A delivery completed later that day is
  not added.

**Webhook**

- One `webhook_events` row is stored per message or status in a request, each holding the full
  request body. A status update is keyed as `<wamid>:<status>`, because `sent`, `delivered` and
  `read` share the message's id.
- A repeated message is not stored again.
- A sender who is not a Ugandan mobile number is kept as `+<digits>` and routed as `unknown`.
- A `SUSPENDED` merchant resolves to `unknown`, following the lookup order in the brief.
  Milestone 2 must handle this before `handle_unknown` becomes self-onboarding.
- `send_flow` takes an optional `body`. The Cloud API requires body text; it defaults to the
  button label.
- A timeout after a send request has left is not retried, because the message may have gone
  out. Failures to connect, 429 and 5xx are retried, up to three attempts.

**Libraries beyond the stack:** `psycopg` (the PostgreSQL driver SQLAlchemy needs) and `ruff`
(lint, development only).

## Dashboard notifications: what needs tackling

"Needs tackling" in the dashboard menu (the bell on a phone) shows one number: everything waiting
for us. It is in the tab title too, like "(3) Overview".

- **Queues**: payments to confirm, deliveries just outside the area, shops waiting for review,
  failed deliveries to deal with, rider applications and sign-ups. Each one empties itself when
  the work is done.
- **Alerts**: messages that couldn't be sent, stuck jobs, EFRIS problems, payment mismatches, a
  missing photo volume and so on. Each stays open until an admin or owner presses **Handled**,
  which records who handled it and when (see *Recently handled*, and the Activity page). Routine
  news, such as a rider arriving or a parcel coming back, never counts.

The badge checks again every 30 seconds. These checks don't count as using the dashboard, so an
idle session still ends after 2 hours. On the notifications page, **Turn on desktop
notifications** lets the browser pop up a notice when something new arrives. This only works
while a dashboard tab is open, even in the background. Nothing is sent once every tab is closed:
WhatsApp messages to ADMIN_PHONES still cover that.

When migration 0017 ran, alerts older than 7 days were marked handled ("before notifications").
