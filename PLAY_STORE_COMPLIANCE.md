# Google Play Console Permission & Privacy Declarations — Sajag SOS

## 1. App Identity
- **App Name:** `Sajag SOS` (no "112", "Police", or "Govt" branding)
- **Application ID (Play Flavor):** `com.sajag.sos`
- **Backup:** `android:allowBackup="false"`
- **Debug / Minification:** Release builds enable R8 (`minifyEnabled true`, `shrinkResources true`) and disable `WebView.setWebContentsDebuggingEnabled` (`BuildConfig.DEBUG` only).

## 2. Product Flavors
- `play` (default for Play Store AAB): Does **not** declare `SEND_SMS` or `READ_PHONE_STATE`. Fallback SMS opens a pre-filled user-confirmed `ACTION_SENDTO` (`smsto:`) intent to the server-configured pilot control-room number (never `112`).
- `sideload` (pilot APK outside Play Store): Adds `SEND_SMS` for offline 2G cellular fallback to the server-configured pilot control-room number.

## 3. Foreground Service & Permission Declarations (Play App Content Form)
- **Foreground Service Types (`location | microphone | camera | dataSync`):**
  > *"Sajag SOS is a personal safety application for citizens in the Kaimur pilot district. Strictly after the user explicitly triggers an SOS in the visible UI (or taps Stop SOS on the persistent notification), the app starts a visible Foreground Service with an ongoing notification and a 'Stop SOS' action to stream real-time GPS location (`location`), ambient audio (`microphone`), and live camera feed (`camera`, omitted automatically when backgrounded under Android 14 rules—falling back transparently to audio + GPS) to the citizen's selected resident station and nearest station."*
- **Background Location (`ACCESS_BACKGROUND_LOCATION`):**
  > *"Used only while an active user-initiated SOS session is running so emergency responders receive continuous location updates if the screen locks or the user switches apps until they tap Stop SOS."*
- **SMS (`SEND_SMS`):** *Not present in `play` flavor.*

## 4. Data Safety & Account Deletion
- In-app bilingual **Privacy Notice & Consent Screen** (English + Hindi) before registration.
- In-app self-service **Delete My Account & Data** (`DELETE /api/citizen/account`) + public Privacy Policy endpoint (`/privacy`).
