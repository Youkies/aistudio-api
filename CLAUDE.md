## Zeabur Deployment

- Project: `AISPlayGround` (`aisplayground`)
- Project ID: `6a789e50e4a69d66638d7611`
- Service: `aistudio-playground`
- Service ID: `6a789e5bec01e16bfb330bb9`
- Environment ID: `6a789e505f062718bc7b8e41`
- Region: `server-6a5b8050f0fbc36c43a4a97d` (`美西`)
- Public URL: `https://aisplayground-west.zeabur.app`
- Persistent volume: `aistudio-data` mounted at `/app/data`
- Authentication: `AISTUDIO_API_KEY` is configured in Zeabur; do not store its value in this repository.

Current production invariants:

- The service is the Playground proxy; the existing Build proxy is a separate Zeabur project and must not be modified by this deployment workflow.
- `/health` is liveness. `/ready` is expected to return 503 until at least one account generation passes fresh-runtime real generation probes.
- Management uses a separate `AISTUDIO_MANAGEMENT_KEY`; anonymous identity uses `AISTUDIO_IDENTITY_KEY`; proxy credentials use the configured encrypted vault. Values belong only in Zeabur Secret/Keychain.
- Keep exactly one service replica. Profile lifetime locking is process-local and rolling overlap/horizontal scale is not supported.
- `CLOAKBROWSER_LICENSE_KEY` is not configured, so the service runs the free CloakBrowser binary and no browser-session seat limit is enforced. Configuring that key switches to the Pro binary, which then denies launches beyond the licensed seat count (`AISTUDIO_RUNTIME_TARGET` plus `AISTUDIO_ENROLLMENT_CONCURRENCY`).
- Runtime capacity is bounded by node memory and activated accounts, not by a license. Each serving runtime measured at roughly 0.5 GB; the host has 8 cores and 32 GB shared with other services, and `MAX_RUNTIME_TARGET` caps the setting at 32 so a typo cannot exhaust the node.
- The latest real canary completed Google login and persistent Profile creation but stopped safely at `project_api_key_required`; no candidate was activated.
- `/admin/accounts` is the operator console plane. It returns account passwords and TOTP secrets in clear text and accepts either `AISTUDIO_MANAGEMENT_KEY` or the inference API key, so it must never be exposed anonymously. Records live at `data/accounts/<id>/credentials.json` (0600) on the persistent volume and are excluded from the build context.
- Console import queues an enrollment job per row. Login concurrency is `AISTUDIO_ENROLLMENT_CONCURRENCY`, shared with encrypted Profile import; raising it consumes additional browser sessions from the same license budget.
- An activated account is cold inventory. Only `AISTUDIO_RUNTIME_TARGET` accounts hold a live browser; the supervisor refills the pool every 30 seconds and a full pool leaves newly activated accounts waiting.

Redeploy this existing service with:

```sh
npx zeabur@latest deploy \
  --project-id 6a789e50e4a69d66638d7611 \
  --service-id 6a789e5bec01e16bfb330bb9 \
  --json
```
