# Station Computer Setup & Operating Guide (English + हिन्दी)

---

## Part 1: English Guide (For Station IT / Nodal Officer)

### Prerequisites
- Windows 10 / 11 PC at the Police Station desk (`64-bit`).
- Internet connectivity to the Sajag VPS domain (no public inbound ports needed at the station).
- Microsoft Edge WebView2 Runtime (included on Windows 11; installed automatically if missing).

### Step 1: Install the Dashboard App
1. Run the signed installer `SajagPoliceCAD-Setup-1.0.0.exe` (built from `desktop/installer/SajagPoliceCAD.iss`).
2. Verify `config.json` in the installation folder (or `AppData\Local\SajagPoliceCAD\config.json`) points to your district HTTPS server URL:
   ```json
   {
     "serverUrl": "https://your-sajag-vps-domain"
   }
   ```
   *(You can also configure this later via the **⚙️ Server URL** button inside the app.)*

### Step 2: Generate Enrollment Code (District Nodal Officer Only)
On the server / admin console, issue a **single-use 48-hour enrollment code** for the station officer:
```bash
python admin_tool.py enroll --station STN-BHABHUA --officer PNO-1001
```
Share the generated code (`XXXX-XXXX-XXXX`) securely with the officer.

### Step 3: Officer Registration & Approval
1. Launch **Sajag Police CAD** from the Desktop shortcut.
2. Click the **Register** tab in the login dialog.
3. Enter **Full Name**, **PNO / Badge ID**, choose your **Police Station**, paste the **Enrollment Code**, and set a strong password (`>= 8` characters).
4. Ask the District Nodal Officer to approve the account:
   ```bash
   python admin_tool.py approve --officer PNO-1001
   ```
5. Switch to **Sign In** and log in using your Officer ID and Password (+ TOTP if enabled).
   - Your JWT session is stored encrypted in **Windows DPAPI** (auto-logs out after **8 hours** or **15 minutes** idle).

### Step 4: Handling an Active SOS
- When an alert arrives: loud alarm sounds + taskbar flashes.
- Click **✅ Acknowledge** within **30 seconds** (otherwise dashboards flash red and escalate).
- View the OpenStreetMap live tracker + camera stream.
- When resolved, click **🔒 Close Incident** and enter a mandatory closure reason/outcome.

---

## भाग 2: हिंदी मार्गदर्शिका (थाना कंप्यूटर इंस्टॉलेशन एवं संचालन)

### आवश्यक शर्तें
- पुलिस स्टेशन डेस्क पर Windows 10 या Windows 11 कंप्यूटर।
- सजग (Sajag) सर्वर से जुड़ने के लिए सामान्य इंटरनेट कनेक्शन।

### चरण 1: डैशबोर्ड ऐप इंस्टॉल करें
1. अपने कंप्यूटर पर इंस्टॉलर **`SajagPoliceCAD-Setup-1.0.0.exe`** चलाएं।
2. इंस्टॉलेशन फ़ोल्डर में `config.json` (या ऐप के अंदर **⚙️ Server URL** सेटिंग) में अपने जिले के सर्वर का HTTPS पता सेट करें।

### चरण 2: एनरोलमेंट कोड प्राप्त करें (नोडल अधिकारी द्वारा)
- जिला नोडल अधिकारी द्वारा `admin_tool.py enroll` कमांड से आपको **48 घंटे के लिए एक बार उपयोग होने वाला एनरोलमेंट कोड** दिया जाएगा।

### चरण 3: अधिकारी रजिस्ट्रेशन और लॉगिन
1. डेस्कटॉप शॉर्टकट से **Sajag Police CAD** खोलें।
2. **Register** टैब पर क्लिक करें और अपना **नाम**, **PNO / बैज आईडी**, अपना **थाना (Police Station)**, **एनरोलमेंट कोड** और नया पासवर्ड डालकर सबमिट करें।
3. नोडल अधिकारी द्वारा अकाउंट स्वीकृत (`approve`) होने के बाद **Sign In** टैब से लॉगिन करें।
   - सुरक्षा के लिए डैशबोर्ड **15 मिनट निष्क्रिय रहने** या **8 घंटे की ड्यूटी पूरी होने पर** अपने आप लॉगआउट हो जाएगा।

### चरण 4: SOS अलर्ट आने पर क्या करें
1. नया SOS आने पर तेज़ अलार्म बजेगा और नीचे टास्कबार चमकेगा।
2. **30 सेकंड के भीतर `✅ Acknowledge` बटन दबाएं** — समय पर स्वीकार न करने पर सभी डैशबोर्ड पर लाल चेतावनी दिखेगी और रेजिडेंट थाने को अलर्ट जाएगा।
3. लाइव लोकेशन (OpenStreetMap) और कैमरा फ़ीड देखकर तुरंत पेट्रोल यूनिट भेजें।
4. कार्रवाई पूरी होने पर **`🔒 Close Incident`** दबाएं और **अनिवार्य कारण / परिणाम (Outcome)** लिखकर केस बंद करें।
5. यदि इंटरनेट कटने पर ऊपर लाल **`DISCONNECTED`** पट्टी दिखे, तो कार्ड पर दिख रहे नागरिक के फ़ोन नंबर पर सीधे कॉल करें।
