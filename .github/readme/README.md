# README media

`demo.html` holds the illustrated demo. Its quoted messages come from `chatvault-mcp mcp --demo`.
Regenerate with Playwright and ffmpeg:

```sh
PLAYWRIGHT=/path/to/playwright-core CHROME=/path/to/chrome node .github/readme/render.cjs
```

Upload `social-preview.png` under Settings → General → Social preview.
