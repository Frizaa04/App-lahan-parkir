// ESP32 - Penyedia sensor, penerima sinkronisasi slot, penggerak palang
// Library: ESP32Servo (Library Manager Arduino IDE)
#include <WiFi.h>
#include <WebServer.h>
#include <ESP32Servo.h>

const char* WIFI_SSID = "MeowMeowNig";
const char* WIFI_PASS = "ilovemyself";

const int TRIG_A = 27, ECHO_A = 26;   // sensor masuk
const int TRIG_B = 33, ECHO_B = 32;   // sensor keluar
const int SERVO_PIN = 13;

const int SUDUT_DEFAULT = 0;                     // posisi tertutup
const int SUDUT_BUKA    = SUDUT_DEFAULT + 90;    // posisi terbuka
const unsigned long DURASI_BUKA_MS = 5000;

// --- Mitigasi daya lemah (servo + WiFi dari satu USB) ---
const int  LANGKAH_DERAJAT = 3;     // gerak bertahap: arus puncak servo jauh lebih kecil
const int  JEDA_LANGKAH_MS = 18;    // makin besar = makin lambat & makin ringan
const bool LEPAS_SETELAH_GERAK = true;  // lepas sinyal setelah sampai: hentikan getar & hemat arus

WebServer server(80);
Servo palang;

int slotTerpakai = 0;
int sudutSekarang = SUDUT_DEFAULT;
bool palangTerbuka = false;
unsigned long waktuBuka = 0;

// Gerakkan servo bertahap ke target (blocking singkat, ~0,5 detik)
void gerak(int target) {
  target = constrain(target, 0, 180);
  if (!palang.attached()) {
    palang.attach(SERVO_PIN, 600, 2300);
    palang.write(sudutSekarang);   // mulai dari posisi yang diketahui
    delay(60);
  }
  while (sudutSekarang != target) {
    if (abs(target - sudutSekarang) <= LANGKAH_DERAJAT) sudutSekarang = target;
    else sudutSekarang += (target > sudutSekarang) ? LANGKAH_DERAJAT : -LANGKAH_DERAJAT;
    palang.write(sudutSekarang);
    delay(JEDA_LANGKAH_MS);
  }
  delay(250);                       // beri waktu servo menyelesaikan gerakan
  if (LEPAS_SETELAH_GERAK) palang.detach();
}

// Baca jarak (cm). Return -1 jika timeout/gagal.
float bacaSekali(int trig, int echo) {
  digitalWrite(trig, LOW);  delayMicroseconds(2);
  digitalWrite(trig, HIGH); delayMicroseconds(10);
  digitalWrite(trig, LOW);
  unsigned long dur = pulseIn(echo, HIGH, 25000UL); // timeout 25 ms (~4 m)
  if (dur == 0) return -1;
  return dur * 0.0343f / 2.0f;
}

// Median dari 3 pembacaan -> lebih tahan noise
float bacaJarak(int trig, int echo) {
  float v[3];
  for (int i = 0; i < 3; i++) {
    v[i] = bacaSekali(trig, echo);
    delay(10);
  }
  for (int i = 0; i < 2; i++)
    for (int j = i + 1; j < 3; j++)
      if (v[j] < v[i]) { float t = v[i]; v[i] = v[j]; v[j] = t; }
  return v[1];
}

void handleSensor() {
  float a = bacaJarak(TRIG_A, ECHO_A);
  float b = bacaJarak(TRIG_B, ECHO_B);
  String json = "{\"a\":" + String(a, 1) +
                ",\"b\":" + String(b, 1) +
                ",\"slot_terpakai\":" + String(slotTerpakai) +
                ",\"palang\":" + (palangTerbuka ? "true" : "false") + "}";
  server.send(200, "application/json", json);
}

void handleSetSlot() {
  if (!server.hasArg("val")) {
    server.send(400, "application/json", "{\"ok\":false,\"err\":\"val kosong\"}");
    return;
  }
  slotTerpakai = server.arg("val").toInt();
  server.send(200, "application/json", "{\"ok\":true,\"slot_terpakai\":" + String(slotTerpakai) + "}");
}

// Kalibrasi: /atur_sudut?val=45
void handleAturSudut() {
  if (!server.hasArg("val")) {
    server.send(400, "text/plain", "pakai /atur_sudut?val=0..180");
    return;
  }
  int v = constrain(server.arg("val").toInt(), 0, 180);
  Serial.printf(">> kalibrasi: servo %d -> %d derajat\n", sudutSekarang, v);
  server.send(200, "text/plain", "servo ke " + String(v));  // balas dulu, baru gerak
  gerak(v);
}

void handleBukaPalang() {
  Serial.printf(">> /buka_palang diterima, servo %d -> %d\n", sudutSekarang, SUDUT_BUKA);
  server.send(200, "application/json", "{\"ok\":true}");     // balas dulu, baru gerak
  gerak(SUDUT_BUKA);
  palangTerbuka = true;
  waktuBuka = millis();            // timer di-reset jika dipanggil lagi saat masih terbuka
}

void setup() {
  Serial.begin(115200);
  pinMode(TRIG_A, OUTPUT); pinMode(ECHO_A, INPUT);
  pinMode(TRIG_B, OUTPUT); pinMode(ECHO_B, INPUT);

  ESP32PWM::allocateTimer(0);
  palang.setPeriodHertz(50);
  palang.attach(SERVO_PIN, 600, 2300);
  palang.write(SUDUT_DEFAULT);     // posisi awal = default (tertutup)
  delay(600);
  if (LEPAS_SETELAH_GERAK) palang.detach();

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  WiFi.setTxPower(WIFI_POWER_11dBm);  // kurangi lonjakan arus WiFi (jarak dekat tetap cukup)
  Serial.print("Menyambung WiFi");
  while (WiFi.status() != WL_CONNECTED) { delay(400); Serial.print("."); }
  Serial.println();
  Serial.print("IP ESP32: "); Serial.println(WiFi.localIP());

  server.on("/sensor", handleSensor);
  server.on("/set_slot", handleSetSlot);
  server.on("/buka_palang", handleBukaPalang);
  server.on("/atur_sudut", handleAturSudut);
  server.begin();
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    WiFi.disconnect();
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    delay(3000);
    return;
  }

  server.handleClient();

  // Tutup palang otomatis (non-blocking terhadap server sampai saat menutup)
  if (palangTerbuka && millis() - waktuBuka >= DURASI_BUKA_MS) {
    palangTerbuka = false;
    gerak(SUDUT_DEFAULT);
    Serial.println(">> palang kembali ke default");
  }
}