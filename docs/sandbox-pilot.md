# Sandbox pilot: running Menions on the Kapso test number

Until Meta verifies Menions Hub, the bot answers on Kapso's shared test number,
**+56 9 2040 3095**, not on +256 772 130581. Only phones activated by hand can use it.

## Once, before the first client (admin)

1. Kapso: open the **Menions Hub** project (the one with *Sandbox WhatsApp*). Create an API key
   under the project's API keys, and top up the project's **credits**. Sandbox messages are paid from
   credits, not from the plan's message allowance.
2. Railway: write down the current values of these variables, then change them:

   | Variable | Sandbox value |
   | --- | --- |
   | `KAPSO_API_KEY` | the Menions Hub key from step 1 |
   | `WHATSAPP_PHONE_NUMBER_ID` | `597907523413541` |
   | `WHATSAPP_DISPLAY_NUMBER` | `56920403095` |
   | `WHATSAPP_TEMPLATES` | empty (the sandbox can't send templates) |
   | `WHATSAPP_UPDATE_TEMPLATE` | empty |
   | `WHATSAPP_SANDBOX` | `true` |
   | `SIGNUP_SECRET` | a long random string, the same as the website's (Vercel) |

   Leave `KAPSO_WEBHOOK_SECRET` as it is: the sandbox webhook already uses the same secret and
   points at `https://api.menions.com/webhooks/whatsapp`.
3. Activate the admin phone (0780 448611) as below, send `/help`, and check the bot answers.

## Website sign-ups (the usual way in)

People fill in *Get started* on menions.com. Each sign-up appears on the dashboard under **Sign-ups**
and the admin phones get a WhatsApp alert. For each one: tap **Open Kapso sandbox**, then **Add session** on
Sandbox WhatsApp; right-click **Open WhatsApp** → *Copy link address* and paste it into the sign-up;
tap **Send them the code** and send the ready-made message from your WhatsApp. It asks them to save
the number as *Menions services* and has the one-tap link. One new session per person: the first
phone to send its message is the one activated, within 15 minutes. When they write to the bot, the sign-up is marked activated.

## Every new merchant and rider (about 2 minutes)

1. Kapso → Menions Hub → **Phone numbers → Sandbox WhatsApp → Add session**. A "Test number"
   session appears, *Pending activation*, with a QR code and **Open WhatsApp**.
2. Get that message to them: paste the Open WhatsApp link on the Sign-ups page and send it, or let them
   scan the QR if they're with you. They send it to **+56 9 2040 3095** within **15 minutes** and get
   a confirmation; the session then shows their number as *Active*.
3. They save the number as **Menions services**.
4. They send `hi`:
   - a **merchant** registers the shop and chooses a plan;
   - a **rider** applies (or is added with `/rider add`);

A code that has expired: create the session again. A phone activated again replaces its old
session, which is harmless.

## What doesn't work on the sandbox

- **Nothing reaches a phone that hasn't been activated.** Delivery customers usually aren't, so the shop
  shares their location: after booking (or in *My orders*) tap *Share their location*, ask the customer where
  they are, and send that place. The shop gets the delivery code to pass on to the customer.
- **No templates.** Nobody gets a message after 24 hours of silence: no renewal reminders, morning
  shift messages, or bonus-day reminders. Riders should message the bot each day before their shift.
  Missed messages are listed in `/alerts`.
- Chats show a Chilean number with no Menions name.

## When Meta verifies Menions Hub

1. Railway: put back the values written down in step 2, with
   `WHATSAPP_TEMPLATES=menions_delivery_location,menions_parcel_picked_up,menions_order_cancelled,menions_receipt,menions_plan_balance,menions_plan_ended,menions_shop_approved,menions_shift_today`
   and `WHATSAPP_UPDATE_TEMPLATE=menions_update`, and `WHATSAPP_SANDBOX=false`.
2. Kapso: deactivate the sandbox webhook (Menions Hub → Sandbox WhatsApp → webhooks).
3. From the admin phone, on the real number: `/moveback DAYS` (DAYS = days spent on the sandbox).
   It shows how many plans and people it covers. Then `/moveback DAYS confirm`: every plan that ran
   during the sandbox ends DAYS later, and every merchant and rider is told to use the real number.
   It runs only once.
