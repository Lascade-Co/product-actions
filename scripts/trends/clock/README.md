# Secondary Mac clock

These are installation files only; this change does not install or start a job.
Deploy the site migration and API first, then merge product-actions and run both
fast and full dry previews on main before starting this clock.

1. Install GitHub CLI on the SECONDARY Mac. Create a fine-grained token restricted
   to `Lascade-Co/product-actions`, Actions: write (plus GitHub's mandatory metadata
   read). Store it with Keychain Access as a generic password: service
   `marineradar-trends-actions`, account the Mac login username. Do not put the
   token in this repository, a plist, shell history, or a command argument.
2. Create a heartbeat monitor in the existing OneUptime service, with an alert
   threshold greater than 15 minutes (30 minutes recommended). Store its private
   heartbeat URL in Keychain Access: service `marineradar-trends-heartbeat`, same
   account. The existing deployment's monitor identifier was not present in this
   repo; its URL must be supplied by the owner.
3. Put `dispatch.sh` at a stable absolute path. Replace
   `REPLACE_WITH_ABSOLUTE_PATH` in a local copy of the plist with that directory.
   Copy the edited plist to `~/Library/LaunchAgents/com.lascade.trends-clock.plist`.
4. Validate with `plutil -lint ~/Library/LaunchAgents/com.lascade.trends-clock.plist`.
   Start with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.lascade.trends-clock.plist`.
   Stop with `launchctl bootout gui/$(id -u)/com.lascade.trends-clock`.

The job asks GitHub to run every 900 seconds, explicitly with `dry_run=false`.
`TRENDS_LIVE` remains the master switch. The full mode hint occurs every two hours;
the pipeline checks durable last-success times to catch missed or replaced jobs.
The six-hour GitHub schedule remains the fallback. The Mac must stay awake and
logged in. Keychain access must work non-interactively for launchd. A heartbeat is
sent only after a successful dispatch; pipeline results remain in sealed GitHub
logs and Telegram. No story generation or pipeline secrets live on this Mac.
