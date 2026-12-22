# Kit file format

A plain text file. Save it in your scratch folder, not in the repo.

```
title: Monday 1/5/2099
file: monday-all-2099-01-05

=== market-news | Example Co beats, stock drops
img: C:/path/to/chart.png | example-co-chart.png | Example Co, daily chart
note: The paste said revenue was $5B. The release says $4.2B, so the post uses that.
---
### $EXMP beat and still fell
Message text, exactly as it should be pasted.

=== trading-picks | Example levels
---
### Levels for the week
...
```

- `file:` needs the date. It names the page and the saved drafts. Building the same name again replaces both.
- `===` starts a message: channel, then a title for the page only.
- `img:` is source path, new file name, caption. Repeat for more images. They are shown in order and attached by hand.
- `note:` is for Qais, beside the message. Never copied.
- `---` ends the header. Everything after it, up to the next `===`, is the message.
