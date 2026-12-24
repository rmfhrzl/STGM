/*
 * STGM - Smart Toll Gate Monitoring
 * Kendali palang (barrier gate) ESP32 + OLED + 2x sensor ultrasonik
 *
 * Endpoint (dipanggil oleh dashboard STGM di PC):
 *   GET /open    -> naikkan palang
 *   GET /close   -> turunkan palang (jeda aman 5 dtk + cek ultrasonik)
 *   GET /status  -> status singkat untuk indikator koneksi dashboard
 *
 * IP perangkat TIDAK lagi ditulis di kode dashboard: setelah WiFi terhubung,
 * IP tampil di OLED. Masukkan IP tersebut di panel "Kontrol Palang (ESP32)"
 * pada dashboard, lalu klik Simpan + Tes.
 */

#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <WiFi.h>
#include <WebServer.h>
#include <WiFiManager.h> // Library tambahan untuk portal WiFi

// ================= PENGATURAN WEB SERVER =================
WebServer server(80);

// ================= PENGATURAN OLED =================
#define SCREEN_WIDTH 128
#define SCREEN_HEIGHT 32
#define OLED_RESET -1
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);

// ================= PENGATURAN PIN =================
#define RPWM_PIN 18
#define LPWM_PIN 19
#define R_EN_PIN 32
#define L_EN_PIN 14
#define TRIG1_PIN 25
#define ECHO1_PIN 26
#define TRIG2_PIN 27
#define ECHO2_PIN 33

// ================= PARAMETER SISTEM =================
#define MOTOR_SPEED 180
#define OPEN_TIME 5000
#define CLOSE_TIME 5000
#define SAFETY_DISTANCE 10
#define PRE_CLOSE_DELAY 5000

// ================= VARIABEL STATE =================
enum SystemState { IDLE, OPENING, WAIT_TO_CLOSE, CLOSING };
SystemState currentState = IDLE;

unsigned long actionStartTime = 0;
unsigned long waitCloseStartTime = 0;
unsigned long lastOledUpdate = 0;

String mainMessage = "KENDARAAN KECIL";
float dist1 = 0;
float dist2 = 0;

void setup() {
  Serial.begin(115200);

  // Inisialisasi Pin Motor & Sensor
  pinMode(RPWM_PIN, OUTPUT); pinMode(LPWM_PIN, OUTPUT);
  pinMode(R_EN_PIN, OUTPUT); pinMode(L_EN_PIN, OUTPUT);
  stopActuator();
  pinMode(TRIG1_PIN, OUTPUT); pinMode(ECHO1_PIN, INPUT);
  pinMode(TRIG2_PIN, OUTPUT); pinMode(ECHO2_PIN, INPUT);

  // Inisialisasi OLED
  if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    Serial.println(F("Gagal inisialisasi OLED"));
    for (;;);
  }

  // Tampilan OLED Mode WiFi Manager
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 0);
  display.println("Connecting WiFi...");
  display.setCursor(0, 12);
  display.println("If failed, connect to");
  display.setCursor(0, 22);
  display.println("AP: SmartToll_AP");
  display.display();

  // ================= INISIALISASI WIFI MANAGER =================
  WiFiManager wifiManager;

  // Hapus komentar baris di bawah ini HANYA JIKA Anda ingin menghapus
  // history WiFi yang tersimpan sebelumnya di ESP32 (untuk pengujian)
  // wifiManager.resetSettings();

  // Memulai WiFi Manager (Jika WiFi sebelumnya tidak ada/mati, ESP32 buat Hotspot)
  if (!wifiManager.autoConnect("SmartToll_AP", "capstonekerenbanget")) {
    Serial.println("Gagal terhubung dan timeout");
    // Reset ESP32 jika gagal
    ESP.restart();
    delay(1000);
  }

  // Jika berhasil melewati autoConnect, artinya WiFi sudah tersambung
  Serial.println("\nWiFi Terhubung!");
  Serial.print("IP Address: ");
  Serial.println(WiFi.localIP());

  // Tampilkan IP di OLED agar mudah dibaca untuk disalin ke dashboard
  display.clearDisplay();
  display.setTextSize(1);
  display.setCursor(0, 0);
  display.println("WIFI CONNECTED!");
  display.setCursor(0, 16);
  display.setTextSize(2);
  display.println(WiFi.localIP());
  display.display();
  delay(4000); // Tahan 4 detik agar IP bisa dibaca dengan santai

  // Kembalikan ke tampilan default "KENDARAAN KECIL/BESAR"
  tampilkanOLED();

  // Setup Routing Web Server
  server.on("/open", handleOpen);
  server.on("/close", handleClose);
  server.on("/status", handleStatus);
  server.begin();
  Serial.println("HTTP Server siap menerima perintah dashboard STGM.");
}

void loop() {
  // Tangani request web server dari dashboard
  server.handleClient();

  // 1. Baca Sensor
  dist1 = bacaJarak(TRIG1_PIN, ECHO1_PIN);
  dist2 = bacaJarak(TRIG2_PIN, ECHO2_PIN);
  bool adaHalangan = ((dist1 > 0 && dist1 <= SAFETY_DISTANCE) || (dist2 > 0 && dist2 <= SAFETY_DISTANCE));

  // 2. Logika State Machine & Timer Non-Blocking
  if (currentState == OPENING) {
    if (millis() - actionStartTime >= OPEN_TIME) {
      stopActuator();
      currentState = IDLE;
    }
  }
  else if (currentState == WAIT_TO_CLOSE) {
    if (adaHalangan) {
      waitCloseStartTime = millis();
    } else {
      if (millis() - waitCloseStartTime >= PRE_CLOSE_DELAY) {
        currentState = CLOSING;
        actionStartTime = millis();
        mainMessage = "KENDARAAN KECIL";
        tutupPalang();
      }
    }
  }
  else if (currentState == CLOSING) {
    if (adaHalangan) {
      unsigned long waktuSudahTurun = millis() - actionStartTime;
      bukaPalang();
      currentState = OPENING;
      actionStartTime = millis() - (OPEN_TIME - waktuSudahTurun);
      mainMessage = "KENDARAAN BESAR";
    }
    else if (millis() - actionStartTime >= CLOSE_TIME) {
      stopActuator();
      currentState = IDLE;
    }
  }

  // 3. Update OLED (Perbarui layar hanya setiap 200ms)
  if (millis() - lastOledUpdate >= 200) {
    tampilkanOLED();
    lastOledUpdate = millis();
  }
}

// ================= HANDLER WEB SERVER =================
void handleOpen() {
  if (currentState != OPENING) {
    currentState = OPENING;
    actionStartTime = millis();
    mainMessage = "KENDARAAN BESAR";
    bukaPalang();
    Serial.println("Perintah OPEN dari dashboard diterima");
  }
  // Berikan balasan status HTTP 200 OK ke dashboard
  server.send(200, "text/plain", "Palang Dibuka");
}

void handleClose() {
  if (currentState != CLOSING && currentState != WAIT_TO_CLOSE) {
    currentState = WAIT_TO_CLOSE;
    waitCloseStartTime = millis();
    Serial.println("Perintah CLOSE dari dashboard diterima. Observasi 5 detik...");
  }
  // Berikan balasan status HTTP 200 OK ke dashboard
  server.send(200, "text/plain", "Proses Menutup Palang");
}

void handleStatus() {
  // Dipakai dashboard untuk indikator "Terhubung" dan informasi singkat.
  String st = "IDLE";
  if (currentState == OPENING) st = "OPENING";
  else if (currentState == WAIT_TO_CLOSE) st = "WAIT_TO_CLOSE";
  else if (currentState == CLOSING) st = "CLOSING";

  String body = "OK " + st;
  body += " d1=" + String(dist1, 1) + "cm";
  body += " d2=" + String(dist2, 1) + "cm";
  server.send(200, "text/plain", body);
}

// ================= FUNGSI SENSOR ULTRASONIC =================
float bacaJarak(int trigPin, int echoPin) {
  digitalWrite(trigPin, LOW); delayMicroseconds(2);
  digitalWrite(trigPin, HIGH); delayMicroseconds(10);
  digitalWrite(trigPin, LOW);
  long duration = pulseIn(echoPin, HIGH, 25000);
  if (duration == 0) return 0;
  return duration * 0.0343 / 2.0;
}

// ================= FUNGSI KONTROL MOTOR =================
void bukaPalang() {
  digitalWrite(R_EN_PIN, HIGH); digitalWrite(L_EN_PIN, HIGH);
  analogWrite(RPWM_PIN, MOTOR_SPEED); analogWrite(LPWM_PIN, 0);
}
void tutupPalang() {
  digitalWrite(R_EN_PIN, HIGH); digitalWrite(L_EN_PIN, HIGH);
  analogWrite(RPWM_PIN, 0); analogWrite(LPWM_PIN, MOTOR_SPEED);
}
void stopActuator() {
  digitalWrite(R_EN_PIN, LOW); digitalWrite(L_EN_PIN, LOW);
  analogWrite(RPWM_PIN, 0); analogWrite(LPWM_PIN, 0);
}

// ================= FUNGSI KONTROL OLED =================
void tampilkanOLED() {
  display.clearDisplay();
  display.setTextSize(2);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(10, 0);
  display.print("KENDARAAN");

  if (mainMessage == "KENDARAAN BESAR") {
    display.setCursor(34, 16);
    display.print("BESAR");
  } else {
    display.setCursor(34, 16);
    display.print("KECIL");
  }
  display.display();
}
