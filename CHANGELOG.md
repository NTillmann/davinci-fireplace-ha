# Changelog

## 1.1.1

- Confirm LED, lamp and fan power independently from color, level and speed. A conflicting push requests a power read.
- Reject wrong-type replies. A timed-out connection is replaced, and repeated
  missing GET replies back off for 30, 60, then 300 seconds per property.
  Polling resumes on reply and keeps retrying every five minutes while silent.
- Ordinary SETs can wait up to 15 seconds for a reconnect. A waiting flame On
  expires after three seconds and is never resent after an attempted write.
  A later Off cancels an older waiting On. Pending Off survives reconnects
  and is resent after a missing reply. A newer On waits for that Off and
  must still be within its original deadline.
- Include the latest 60 timestamped transport lines in diagnostics, with endpoint details and unexpected payloads redacted.
