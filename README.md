# Substratum

Turns inbound email into classified, scheduled action items, and shows what is
coming up by day and by topic.

Every email that lands in the inbox is classified with a **due date** and one or
more **topics**. Newsletters are detected before any model call and rolled up
into a single persistent thread per sender, so recurring mail never buries real
work. Gmail access is **read-only** — the only scope requested is
`gmail.readonly`, so the credentials cannot modify the mailbox.

Status: under construction. See `docs/` once deployment notes land.
