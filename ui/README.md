# Card ingest UI

Vite, React, TypeScript, Tailwind v4 and shadcn/ui (Base UI). Build output goes to `dist/`.

```
npm ci
npm run dev        # mock service + Vite on http://127.0.0.1:5173, states at /__mock/
npm run typecheck
npm run lint
npm test
npm run build
npm run serve      # serves dist/ with the CSP header of the real service on :8081
```

The password of the mock is `password`. The service sends `default-src 'self'`: the build has no inline script or style, and `main.tsx` wraps the app in `CSPProvider disableStyleElements`.

The service image builds this folder in its Dockerfile, so a build by hand is only needed to look at it. With Docker only, see "Development and tests" in the top-level README.
