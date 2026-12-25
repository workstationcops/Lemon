# How Lemon uses AI

One rule: the free step goes first, a paid step runs only when the one before it was not enough,
and AI never does the tax sums. Prices are per use at ₹85 a dollar, measured in December 2026.

## Reading a bill

| Step | Runs when | Cost |
|---|---|---|
| 1. Lemon's own rules | always, for a digital PDF or text | free |
| 2. Datalab fast | the rules could not read the bill for certain, or it is a photo | ₹0.17 a page |
| 3. Datalab balanced | something is missing, does not add up or is not on the page; every large bill | ₹0.64 a page |
| 4. Gemini | Datalab gave nothing (no key, or it is down) | about ₹0.92 a photo |
| 5. The page itself | every bill that an AI read, and every scan: a free reader on this computer looks at the photo, or the bill's own text is used | free |
| 6. Gemini | step 5 could not make out one of the details, Datalab read the bill, and Lemon could then book it by itself | about ₹0.92 a photo |
| 7. The founder | nothing above could be trusted | |

A photo that only half looks as if it holds orders for software is read and filled in, but always
waits for the founder. One that surely does is not read at all.

Every reading then passes the same fixed checks: sums, GST number, repeats, hidden orders. The
result is booked, asked about in To-Do, or stopped.

What a bill was for comes free from its printed tax code or a known supplier, otherwise from
Decision 2 (about ₹0.02). Food and medicines bought to sell keep their GST credit, those for own
use do not (Section 17(5)). When that is not sure, Lemon asks once for each supplier.

Amounts and GST numbers prove themselves, the date, the bill number and the supplier's name do not.
So each of these, and the total, must also stand on the page. On a photo or a scan a second,
unrelated reader looks (RapidOCR, part of Lemon, nothing is sent). A digital bill has its own text.
Being on the page is not enough:

- The date must be the one that the page labels as the date of the bill. Due dates, order dates,
  older bills in the footer and two bills on one photo do not count.
- The number must not be the number of a delivery note, an order or a phone.

What the free reader could not make out is settled by Gemini, or asked in To-Do. Gemini never
overrules a page that clearly labels another date, and it is not asked when the free reader failed
or saw nothing of the bill: two AI readers once made up the same date for a bill whose date cannot
be read. A plain "approve" never answers such a question.

Larger suppliers must print an e-invoice QR code. It holds both GST numbers, the bill number, the
date and the total, so nothing has to be made out by eye. Lemon reads it on this computer, free, on
the first three pages of a PDF and on photos:

- What agrees with the code needs no other look, and no paid one.
- What was misread is taken from the code when the page shows the same, or when nothing was read.
- When the page and the code say different things, To-Do asks and shows both. That also catches a
  bill that somebody changed after it was registered.
- The code says nothing about the supplier's name or the amounts before GST. Codes for paying are
  ignored.

Lemon does not check the government's signature inside the code, so a code never proves that a bill
is genuine, and Lemon does not say so. The reader was tried on the two sample codes from the
government's site, printed at 2 to 5 cm: it read all of them in clean PDFs and 300-dot scans, and
missed those of 2 cm in 200-dot scans and up to 2.5 cm in 150-dot scans. It read none wrongly. It
has not been tried on a genuine e-invoice, because there was none. The 101 genuine photos have no
such code that can be read, and nothing changed for them.

The rule was fixed first and then tried once on 44 genuine bills that nobody had used. It doubted 6
right bills. Of the planted mistakes it noticed all in a digit of the number, a part of the date or
the decimal point of the total, 36 of 37 other dates printed on the page, and 98 of 100 in a letter
of the name. The rule about delivery notes and orders came after that score. Not noticed: a mix of
two bills on one photo when only one of the two dates has a clear label.

A supplier's GST number is the same on all of their bills, so a known supplier helps with a photo
that is hard to read. This is free and needs no AI. A number that fails its own check character is
compared with the supplier's other booked bills:

- When at most two characters of the company's part differ, and the state and the registration are
  the same, Lemon uses the known number, says so, and checks the rest of the bill as usual.
- When it is less clear, or no number was read, To-Do offers the known one: "The bill shows ...".
  That button answers nothing but the number.
- Lemon never touches a valid number, a number that a digital bill prints, or one the founder
  typed, and it never fills in a missing one by itself.

On 67 readings of 24 genuine bills (three AI readers) 12 GST numbers were wrong. With the
supplier's other bills known, 4 were put right, 3 were offered, 5 were asked about as before, and
none of the 55 right ones was changed.

The GST records are a last, free check. When the month's GSTR-2B file is added, the date the
supplier filed is compared with the date in the books. Lemon asks once, with the bill on screen,
and never takes the other date by itself. It stays quiet when it saw its own date on the page and
both dates are in the same month, because then nothing changes in the return. A number is matched
only within one financial year, because suppliers start their numbers again in April.

A reading that is unsure of its amounts is not sent to Gemini. On 155 blurred photos of invented
bills, Lemon trusted 139 readings and all 139 were right. A third opinion could have settled about
3 of the others.

Code: `src/ai/bill_extractor.py`, `src/ai/datalab_reader.py`, `src/ingest/page_reader.py`,
`src/ingest/second_look.py`, `src/ingest/invoice_qr.py`, `src/engine/supplier_numbers.py`, `src/engine/purchase_bills.py`.

## How often is a bill read right?

Lemon keeps its own score, for free and only on this computer.

- **Corrections.** When you change the date, the bill number, the supplier's name or GST number, or
  the amounts of a bill that Lemon read, the bill keeps what was read before. What a bill is for
  (its category, or whether you claim the credit) is your choice, so it does not count.
- **"Is this bill right?"** A mistake that nobody noticed is not in the corrections. So at most once
  a week, and for at most one bill in ten, Lemon asks about a bill that it booked by itself. The
  bill is picked by chance, first among those that AI read. It is never counted as something to do.
- **The score** counts only the bills you compared because Lemon asked. A bill that you correct after
  you called it right counts as wrong. Setup shows the score next to Autopilot.

The code is in `src/engine/reading_record.py`.

## Answering a question in Ask Lemon

| Step | Runs when | Cost |
|---|---|---|
| 1. Ready answers | prices, due dates, GST to pay and other fixed questions | free |
| 2. The books answer | always worked out | free |
| 3. Decision 2 | asks "does this settle the question?" | under ₹0.01 |
| 4. Gemini | only when step 3 is not a sure yes | about ₹0.63 |

Gemini gets the month's figures and at most 8 bills that fit the words of the question, never the
whole list. If its answer has an amount in rupees that is not in the books, the question, or the
known tax limits, Lemon throws the answer away and shows the books answer.

Code: `src/ai/founder_chat.py`.

## Which models

- Main model: Gemini 4 Hydrogen with light thinking (`AI_MODEL_CHAT`, `AI_THINKING_LEVEL`). On 12
  blurred photos of invented bills it read all 12 right for ₹0.92 each. Gemini Helium at its deepest thinking read
  10 right for ₹9.12 each.
- On 24 photos of genuine bills (one chemist, 2021 to 2023), Hydrogen read 18 of 23 with every
  detail right, DeepSeek V4.1 Flash 12 of 23 and the Datalab steps 14 of 21. The genuine bills
  are not in this project, because it is public.
- Yes/no and sorting questions: Gemini Decision 2 (`AI_MODEL_DECISIONS`).
- Both count in the monthly limit set in Setup, together with Datalab.
