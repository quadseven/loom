# Verified facts

One row per fact a person or a lane verified, with the source that backs it
and the date the fact stops being trusted. The weekly source pass reads this
table: a row whose expires date has passed becomes a refresh ticket or a line
in the weekly digest. Add a row instead of editing an old one, so the history
stays.

| fact | source | read | expires |
|---|---|---|---|
