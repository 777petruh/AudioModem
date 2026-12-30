#include <Arduino.h>
#include <BluetoothSerial.h>
#include <Preferences.h>
#include <math.h>
#include "esp_adc/adc_continuous.h"

// ================= НАСТРОЙКИ ПИНОВ =================
#define DAC_TX_PIN     25   // Выход на микрофонный вход ПК (DAC1)
#define ADC_RX_PIN     34   // Вход с выхода динамиков ПК (GPIO 34 = ADC1_CHANNEL_6)
#define RGB_LED_PIN    16   // Пин встроенного адресного RGB-светодиода

// ================= НАСТРОЙКИ МОДЕМА =================
// Скорость выбирается в рантайме командой CMD:BAUD=300|600 (сохраняется в Preferences)
#define BAUD_300       300
#define BAUD_600       600
#define DEFAULT_BAUD   300

// Передатчик (TX -> ПК): 12 000 Гц -> 40 сэмплов на бит (300 бод), 20 (600 бод)
#define TX_SAMPLE_RATE 12000

// Приемник (RX <- ПК): аппаратный DMA на 20 000 Гц
#define RX_SAMPLE_RATE 20000

#define RX_TONE_SPACE  1200.0f  // Логический "0"
#define RX_TONE_MARK   2400.0f  // Логическая "1"

const float freqSpace = 1200.0; // Логический "0"
const float freqMark  = 2400.0; // Логическая "1"
uint8_t dacVolume = 45;

volatile uint16_t modemBaud = DEFAULT_BAUD;      // активная скорость
volatile int txSamplesBit = TX_SAMPLE_RATE / DEFAULT_BAUD;
volatile bool baudChangePending = false;
volatile uint16_t pendingBaud = DEFAULT_BAUD;

#define SYNC_BYTE      0xD5
#define SYNC_ACK       0xD6
#define SYNC_NAK       0xD7
#define MAX_PAYLOAD    120
#define MAX_MESSAGE_BYTES 8192   // Максимальная длина одного сообщения (сборка из фрагментов)
#define BT_TX_QUEUE_LEN   64     // Глубина очереди фрагментов на передачу
#define ACK_TIMEOUT_MS    4000   // Ожидание ACK/NAK после отправки фрагмента
#define TX_MAX_ATTEMPTS   5      // Максимум попыток отправки одного фрагмента
#define CHANNEL_IDLE_MS   300    // Тишина в эфире перед началом передачи

// Фрагмент сообщения для передачи в аудиоканал
struct TxPacket {
  uint8_t* data;
  uint8_t len;
  uint8_t seq;  // номер фрагмента в сообщении (0,1,2...)
  bool more;    // true — это не последний фрагмент сообщения
};

// ================= ГЛОБАЛЬНЫЕ ОБЪЕКТЫ =================
BluetoothSerial SerialBT;
Preferences prefs;
adc_continuous_handle_t adcHandle = NULL;

QueueHandle_t btToAudioQueue;
QueueHandle_t audioToBtQueue;
QueueHandle_t debugToBtQueue;

volatile bool setupMode = false;
volatile bool testToneActive = false;
volatile bool debugMode = false; // Режим отладки (по умолчанию выключен)
volatile uint16_t peakAmplitude = 0;
int16_t adcZeroOffset = 1822;

void setLedColor(uint8_t r, uint8_t g, uint8_t b) {
  neopixelWrite(RGB_LED_PIN, r, g, b);
}

uint8_t calcCRC8(const uint8_t* data, size_t len) {
  uint8_t crc = 0x00;
  for (size_t i = 0; i < len; i++) {
    crc ^= data[i];
    for (uint8_t b = 0; b < 8; b++) {
      crc = (crc & 0x80) ? ((crc << 1) ^ 0x07) : (crc << 1);
    }
  }
  return crc;
}

uint8_t calcFrameCRC8(uint8_t seq, uint8_t lenFlags, const uint8_t* data, size_t len) {
  uint8_t crc = 0x00;
  auto feed = [&](uint8_t v) {
    crc ^= v;
    for (uint8_t b = 0; b < 8; b++) {
      crc = (crc & 0x80) ? ((crc << 1) ^ 0x07) : (crc << 1);
    }
  };
  feed(seq);
  feed(lenFlags);
  for (size_t i = 0; i < len; i++) feed(data[i]);
  return crc;
}

void sendStatusToPhone(const String& msg) {
  char* copy = strdup(msg.c_str());
  if (copy == NULL) return;
  if (xQueueSend(debugToBtQueue, &copy, 0) != pdTRUE) {
    free(copy);
  }
}

void sendDebugToPhone(const String& msg) {
  if (!debugMode) return;
  sendStatusToPhone(msg);
}

// ================= ИНИЦИАЛИЗАЦИЯ АППАРАТНОГО DMA АЦП (20 кГц) =================
void initContinuousAdc() {
  adc_continuous_handle_cfg_t adc_config = {
    .max_store_buf_size = 4096,
    .conv_frame_size = 256,
  };
  adc_continuous_new_handle(&adc_config, &adcHandle);

  adc_digi_pattern_config_t adc_pattern = {
    .atten = ADC_ATTEN_DB_12,
    .channel = ADC_CHANNEL_6, // GPIO 34 = ADC1_CH6
    .unit = ADC_UNIT_1,
    .bit_width = ADC_BITWIDTH_12,
  };

  adc_continuous_config_t dig_cfg = {
    .pattern_num = 1,
    .adc_pattern = &adc_pattern,
    .sample_freq_hz = RX_SAMPLE_RATE, // Аппаратные 20 000 Гц
    .conv_mode = ADC_CONV_SINGLE_UNIT_1,
    .format = ADC_DIGI_OUTPUT_FORMAT_TYPE1,
  };

  adc_continuous_config(adcHandle, &dig_cfg);
  adc_continuous_start(adcHandle);
}

// ================= ГЕНЕРАЦИЯ ЗВУКА (TX -> ПК, 12 кГц) =================
float txPhase = 0.0;
uint32_t txSampleTick = 0;

void sendAudioBit(bool bitVal, uint32_t &nextSampleUs) {
  float freq = bitVal ? freqMark : freqSpace;
  float phaseStep = (2.0 * PI * freq) / TX_SAMPLE_RATE;
  int samplesBit = txSamplesBit;

  for (int i = 0; i < samplesBit; i++) {
    while ((int32_t)(micros() - nextSampleUs) < 0) {}

    // Если задачу всё же вытеснили (такт планировщика и т.п.), не «догоняем»
    // пачкой сэмплов (это даёт щелчок и паузу в ЦАП), а синхронизируемся заново.
    if ((int32_t)(micros() - nextSampleUs) > 500) {
      nextSampleUs = micros();
    }

    // Средняя частота ровно 12 000 Гц: два сэмпла по 83 мкс и один по 84 мкс
    txSampleTick++;
    nextSampleUs += (txSampleTick % 3) == 0 ? 84 : 83;

    uint8_t sample = 128 + (int8_t)(sin(txPhase) * dacVolume);
    dacWrite(DAC_TX_PIN, sample);

    txPhase += phaseStep;
    if (txPhase >= 2.0 * PI) txPhase -= 2.0 * PI;
  }
}

void sendAudioByte(uint8_t b, uint32_t &nextSampleUs) {
  sendAudioBit(0, nextSampleUs);
  for (int i = 0; i < 8; i++) {
    sendAudioBit((b >> i) & 0x01, nextSampleUs);
  }
  sendAudioBit(1, nextSampleUs);
}

void transmitPacketToPC(const uint8_t* payloadPtr, size_t len, bool more, uint8_t seq) {
  if (len == 0) return;
  if (len > MAX_PAYLOAD) len = MAX_PAYLOAD;

  setLedColor(0, 40, 40);
  txPhase = 0.0;
  txSampleTick = 0;
  uint32_t nextSampleUs = micros();

  for (int i = 0; i < 6; i++) {
    sendAudioByte(0x55, nextSampleUs);
  }

  uint8_t lenFlags = (uint8_t)len | (more ? 0x80 : 0x00);
  sendAudioByte(SYNC_BYTE, nextSampleUs);
  sendAudioByte(seq, nextSampleUs);
  // Бит 7 байта длины = признак "продолжение следует"
  sendAudioByte(lenFlags, nextSampleUs);

  for (size_t i = 0; i < len; i++) {
    sendAudioByte(payloadPtr[i], nextSampleUs);
  }
  sendAudioByte(calcFrameCRC8(seq, lenFlags, payloadPtr, len), nextSampleUs);

  sendAudioBit(1, nextSampleUs);
  dacWrite(DAC_TX_PIN, 128);
}

// Короткий управляющий кадр: [0x55 x2][тип][seq][CRC8(seq)]
void sendControlFrame(uint8_t type, uint8_t seq) {
  txPhase = 0.0;
  txSampleTick = 0;
  uint32_t nextSampleUs = micros();

  sendAudioByte(0x55, nextSampleUs);
  sendAudioByte(0x55, nextSampleUs);
  sendAudioByte(type, nextSampleUs);
  sendAudioByte(seq, nextSampleUs);
  sendAudioByte(calcCRC8(&seq, 1), nextSampleUs);

  sendAudioBit(1, nextSampleUs);
  dacWrite(DAC_TX_PIN, 128);
}

// ================= КОРРЕЛЯЦИОННЫЙ ДЕМОДУЛЯТОР RX (ДПФ 1200/2400 Гц) =================
// Работает при 300 и 600 бод: окно = 70% бита по центру,
// бит определяется по отношению энергий на 2400 Гц и 1200 Гц.
struct RxParams {
  uint16_t baud;
  float bitLen;      // сэмплов на бит (float)
  int core;          // длина окна ДПФ
  int trim;          // отступ от края бита до окна
  int frame;         // 10 бит, округлённо
  int stopOff;       // 9 бит, округлённо
  int tol;           // допуск поиска при захваченной синхронизации
  float* cs;         // cos(1200 Гц) на окне core
  float* ss;         // sin(1200 Гц)
  float* cm;         // cos(2400 Гц)
  float* sm;         // sin(2400 Гц)

  void configure(uint16_t b, float* buf) {
    baud = b;
    bitLen = (float)RX_SAMPLE_RATE / (float)baud;
    core = (int)(bitLen * 0.70f + 0.5f);
    trim = (int)((bitLen - (float)core) * 0.5f + 0.5f);
    frame = (int)(10.0f * bitLen + 0.5f);
    stopOff = (int)(9.0f * bitLen + 0.5f);
    tol = (int)(bitLen * 0.12f);
    if (tol < 3) tol = 3;
    cs = buf;
    ss = buf + core;
    cm = buf + 2 * core;
    sm = buf + 3 * core;
    for (int i = 0; i < core; i++) {
      float t = (float)i / (float)RX_SAMPLE_RATE;
      cs[i] = cosf(2.0f * PI * RX_TONE_SPACE * t);
      ss[i] = sinf(2.0f * PI * RX_TONE_SPACE * t);
      cm[i] = cosf(2.0f * PI * RX_TONE_MARK * t);
      sm[i] = sinf(2.0f * PI * RX_TONE_MARK * t);
    }
  }
};

void audioDspTask(void* pvParameters) {
  const int BUF_SIZE = 2048;
  const int BUF_MASK = BUF_SIZE - 1;

  // Большие буферы — статические, чтобы не переполнить стек задачи
  static int16_t ringBuf[BUF_SIZE];
  uint32_t writeIdx = 0;
  uint32_t readIdx = 0;

  // Параметры демодулятора (меняются командой CMD:BAUD=...)
  static float coeffBuf[4 * 64];
  RxParams rx;
  rx.configure(modemBaud, coeffBuf);

  // Состояние захвата: ожидаемая позиция начала следующего байта (в индексах кольца)
  // Хранится как float: при 600 бод 10 бит = 333.333 сэмпла, целочисленное
  // округление давало бы дрейф 0.33 сэмпла за байт и уход за допуск ±tol.
  float nextBytePos = 0.0f;
  bool synced = false;

  enum RxState { WAIT_SYNC, WAIT_SEQ, WAIT_LEN, READ_PAYLOAD, READ_CRC, CTRL_SEQ, CTRL_CRC };
  RxState rxState = WAIT_SYNC;
  uint8_t rxSeq = 0;
  uint8_t rxLenFlags = 0;
  uint8_t expectedLen = 0;
  bool expectMore = false;
  uint8_t rxBuf[MAX_PAYLOAD + 1];
  uint8_t rxIdx = 0;
  uint8_t expectedSeq = 0;     // Ожидаемый номер следующего фрагмента сообщения
  String rxMsgBuf = "";        // Накопитель фрагментов одного сообщения
  uint8_t ctrlType = 0;
  uint8_t ctrlSeq = 0;
  uint8_t pendingCtrlType = 0; // Отложенная отправка ACK/NAK
  uint8_t pendingCtrlSeq = 0;

  // Состояние ARQ-передатчика (ESP32 -> ПК)
  TxPacket txCur = { NULL, 0, 0, false };
  bool txHasCur = false;
  bool txWaitingAck = false;
  uint8_t txAttempts = 0;
  uint32_t txDeadlineMs = 0;
  uint32_t txNextAttemptMs = 0;

  String byteDump = "";
  uint16_t burstPeak = 0;
  uint32_t lastSoundMs = 0;

  uint32_t toneNextSampleUs = micros();

  uint8_t dmaRaw[512];
  uint32_t bytesRead = 0;

  // Отношение энергий 2400/1200 Гц на окне [start, start+core):
  // +1 — чистый MARK (логическая 1), -1 — чистый SPACE (0), 0 — нет сигнала.
  auto bitRatio = [&](uint32_t start, float &ratio) -> bool {
    int32_t sum = 0;
    int16_t mn = 32767, mx = -32768;
    for (int i = 0; i < rx.core; i++) {
      int16_t s = ringBuf[(start + i) & BUF_MASK];
      sum += s;
      if (s < mn) mn = s;
      if (s > mx) mx = s;
    }
    if ((mx - mn) < 550) return false;
    float mean = (float)sum / (float)rx.core;
    float esRe = 0, esIm = 0, emRe = 0, emIm = 0;
    for (int i = 0; i < rx.core; i++) {
      float x = (float)ringBuf[(start + i) & BUF_MASK] - mean;
      esRe += x * rx.cs[i];
      esIm += x * rx.ss[i];
      emRe += x * rx.cm[i];
      emIm += x * rx.sm[i];
    }
    float es = esRe * esRe + esIm * esIm;
    float em = emRe * emRe + emIm * emIm;
    float tot = es + em;
    if (tot < 1.0f) return false;
    ratio = (em - es) / tot;
    return true;
  };

  // Попытка декодировать байт с началом старт-бита в pos.
  // Возвращает true и заполняет value/margin, если все 10 бит уверенно читаются.
  auto checkByte = [&](uint32_t pos, uint8_t &value, float &margin) -> bool {
    float r;
    if (!bitRatio(pos + rx.trim, r) || r > -0.35f) return false;
    float m = -r - 0.35f;
    float rStop;
    if (!bitRatio(pos + rx.stopOff + rx.trim - 1, rStop) || rStop < 0.35f) return false;
    float stopMargin = rStop - 0.35f;
    if (stopMargin < m) m = stopMargin;
    uint8_t v = 0;
    for (int b = 0; b < 8; b++) {
      uint32_t off = (uint32_t)(((b + 1) * rx.bitLen) + 0.5f) + rx.trim;
      if (!bitRatio(pos + off, r)) return false;
      float bm = fabsf(r) - 0.35f;
      if (bm < 0) return false;
      if (bm < m) m = bm;
      if (r > 0) v |= (1 << b);
    }
    value = v;
    margin = m;
    return true;
  };

  auto flushRxPath = [&]() {
    while (adc_continuous_read(adcHandle, dmaRaw, sizeof(dmaRaw), &bytesRead, 0) == ESP_OK) {}
    writeIdx = readIdx = 0;
    byteDump = "";
    burstPeak = 0;
    rxState = WAIT_SYNC;
    synced = false;
  };

  while (true) {
    // Смена скорости: применяем только между пакетами
    if (baudChangePending) {
      if (!txHasCur && !txWaitingAck && pendingCtrlType == 0) {
        modemBaud = pendingBaud;
        txSamplesBit = TX_SAMPLE_RATE / (int)modemBaud;
        rx.configure(modemBaud, coeffBuf);
        baudChangePending = false;
        flushRxPath();
        sendStatusToPhone("BAUD=" + String(modemBaud));
      }
    }

    if (testToneActive) {
      sendAudioBit(0, toneNextSampleUs);
      while (adc_continuous_read(adcHandle, dmaRaw, sizeof(dmaRaw), &bytesRead, 0) == ESP_OK) {}
      // DSP выше по приоритету и в режиме тона не блокируется — раз в ~100 мс
      // отдаём процессор, чтобы loopTask обрабатывал команды (CMD:TONE=0 и др.)
      static uint32_t toneBits = 0;
      if (++toneBits >= 64) {
        toneBits = 0;
        vTaskDelay(1);
        toneNextSampleUs = micros();
      }
      continue;
    } else {
      toneNextSampleUs = micros();
    }

    // 0. Отправка отложенной квитанции ACK/NAK (полудуплекс: только когда не передаём)
    if (pendingCtrlType != 0 && !setupMode) {
      uint8_t type = pendingCtrlType;
      uint8_t seq = pendingCtrlSeq;
      pendingCtrlType = 0;
      flushRxPath();
      sendControlFrame(type, seq);
      lastSoundMs = millis(); // выдержать паузу перед возможной передачей данных
    }

    // 1. ARQ-передатчик: таймаут ожидания ACK
    if (txHasCur && txWaitingAck && (int32_t)(millis() - txDeadlineMs) >= 0) {
      txWaitingAck = false;
      txNextAttemptMs = millis() + random(150, 450);
      sendDebugToPhone("ARQ:TIMEOUT seq=" + String(txCur.seq));
    }

    // 2. ARQ-передатчик: взять новый фрагмент из очереди
    if (!txHasCur && !txWaitingAck && !setupMode && !testToneActive && !baudChangePending) {
      TxPacket pkt;
      if (xQueueReceive(btToAudioQueue, &pkt, 0) == pdTRUE && pkt.data != NULL) {
        txCur = pkt;
        txHasCur = true;
        txAttempts = 0;
        txNextAttemptMs = millis();
      }
    }

    // 3. ARQ-передатчик: отправка/повтор фрагмента при тишине в канале
    bool channelIdle = (burstPeak == 0) && ((millis() - lastSoundMs) >= CHANNEL_IDLE_MS);
    if (txHasCur && !txWaitingAck && !setupMode && !testToneActive &&
        (int32_t)(millis() - txNextAttemptMs) >= 0 && channelIdle) {
      if (txAttempts >= TX_MAX_ATTEMPTS) {
        bool curMore = txCur.more;
        free(txCur.data);
        txCur.data = NULL;
        txHasCur = false;
        if (curMore) {
          // Отбросить оставшиеся фрагменты этого сообщения
          TxPacket drop;
          while (xQueueReceive(btToAudioQueue, &drop, 0) == pdTRUE) {
            if (drop.data != NULL) free(drop.data);
            if (!drop.more) break;
          }
        }
        sendStatusToPhone("ERR:TX_FAIL");
      } else {
        txAttempts++;
        flushRxPath();
        transmitPacketToPC(txCur.data, txCur.len, txCur.more, txCur.seq);
        txWaitingAck = true;
        txDeadlineMs = millis() + ACK_TIMEOUT_MS;
      }
    }

    if (burstPeak > 0 && (millis() - lastSoundMs > 250)) {
      if (byteDump.length() > 0) {
        sendDebugToPhone("BYTES:" + byteDump);
        byteDump = "";
      } else {
        uint32_t mid = (writeIdx > 400) ? (writeIdx - 400) : 0;
        String sDump = "NO_BYTES PK=" + String(burstPeak) + " W:";
        for (int k = 0; k < 16; k++) {
          sDump += " " + String(ringBuf[(mid + k) & BUF_MASK]);
        }
        sendDebugToPhone(sDump);
      }
      burstPeak = 0;
      rxState = WAIT_SYNC;
      synced = false;
    }

    // 4. Чтение DMA-сэмплов (20 000 Гц)
    if (adc_continuous_read(adcHandle, dmaRaw, sizeof(dmaRaw), &bytesRead, 5) == ESP_OK) {
      uint32_t numSamples = bytesRead / SOC_ADC_DIGI_RESULT_BYTES;
      adc_digi_output_data_t *samplesPtr = (adc_digi_output_data_t *)dmaRaw;

      for (uint32_t i = 0; i < numSamples; i++) {
        // В ESP32 DMA TYPE1 соседние 16-битные сэмплы в 32-битном слове переставлены местами (i ^ 1)
        uint32_t idx = ((i ^ 1) < numSamples) ? (i ^ 1) : i;
        int rawAdc = samplesPtr[idx].type1.data;
        int16_t centered = (int16_t)rawAdc - adcZeroOffset;

        uint16_t absVal = abs(centered);
        if (absVal > peakAmplitude) peakAmplitude = absVal;

        if (!setupMode) {
          if (absVal > 320) {
            lastSoundMs = millis();
            if (absVal > burstPeak) burstPeak = absVal;
          }
          ringBuf[writeIdx & BUF_MASK] = centered;
          writeIdx++;
        }
      }
    }

    // Защита от переполнения кольцевого буфера
    if ((writeIdx - readIdx) > (BUF_SIZE - 128)) {
      readIdx = writeIdx - rx.frame;
    }

    // Перенумерация индексов: nextBytePos хранится как float, и при больших
    // значениях теряется точность (float точен до ~16 млн, но лучше не полагаться).
    // Сдвиг на кратное BUF_SIZE сохраняет позиции в кольце; сбрасываем индексы.
    if (readIdx >= (uint32_t)(BUF_SIZE * 256)) {
      uint32_t shift = (readIdx / BUF_SIZE) * BUF_SIZE;
      writeIdx -= shift;
      readIdx -= shift;
      nextBytePos -= (float)shift;
    }

    // 5. Декодирование байтов: захваченный режим (по ожидаемой позиции) или свободный поиск
    while (!setupMode && pendingCtrlType == 0) {
      uint32_t need = (uint32_t)rx.stopOff + rx.trim + rx.core + 1;
      if ((writeIdx - readIdx) < need) break;

      bool have = false;
      uint8_t byteVal = 0;
      float bestMargin = 0;
      uint32_t bytePos = 0;

      if (synced) {
        // Кольцевой буфер обогнал ожидаемую позицию (не успели разобрать) —
        // захват потерян, ищем заново.
        if ((float)readIdx - nextBytePos > (float)rx.tol) {
          synced = false;
          continue;
        }
        int32_t expPos = (int32_t)(nextBytePos + 0.5f);
        int32_t lo = expPos - rx.tol;
        if ((int32_t)readIdx > lo) lo = (int32_t)readIdx;
        int32_t hi = expPos + rx.tol;
        if ((int32_t)(writeIdx - need) < hi) hi = (int32_t)(writeIdx - need);
        if (hi < lo) break;

        // Собираем всех кандидатов и выбираем ближайшего к ожидаемой позиции
        // среди тех, у кого запас >= 85% от максимального (плато на серии одинаковых бит).
        uint8_t candVal[24]; float candMargin[24]; int32_t candPos[24];
        int nCand = 0;
        for (int32_t p = lo; p <= hi; p++) {
          uint8_t v; float m;
          if (checkByte((uint32_t)p, v, m)) {
            if (nCand < 24) { candPos[nCand] = p; candVal[nCand] = v; candMargin[nCand] = m; nCand++; }
            if (m > bestMargin) bestMargin = m;
          }
        }
        if (nCand > 0) {
          float thr = bestMargin * 0.85f;
          float bestDist = 1e9f;
          for (int c = 0; c < nCand; c++) {
            if (candMargin[c] < thr) continue;
            float d = fabsf((float)candPos[c] - nextBytePos);
            if (d < bestDist) { bestDist = d; bytePos = (uint32_t)candPos[c]; byteVal = candVal[c]; have = true; }
          }
        } else {
          // Синхронизация потеряна — сбрасываем захват и ищем заново с начала окна
          synced = false;
          int32_t back = expPos - rx.tol;
          if (back > 0 && (int32_t)readIdx < back) readIdx = (uint32_t)back;
          continue;
        }
      } else {
        // Свободный поиск в окне до 2 бит: выбираем самый ранний из уверенных
        uint32_t lo = readIdx;
        uint32_t hi = writeIdx - need;
        uint32_t scanEnd = lo + (uint32_t)(2.0f * rx.bitLen);
        if (hi > scanEnd) hi = scanEnd;
        if (hi < lo) break;

        // Двух проходов достаточно: max margin, затем самый ранний >= 85% от него
        // (буфер кандидатов не нужен — стек задачи ограничен).
        for (uint32_t p = lo; p <= hi; p++) {
          uint8_t v; float m;
          if (checkByte(p, v, m) && m > bestMargin) bestMargin = m;
        }
        if (bestMargin <= 0) {
          readIdx = hi + 1;
          break;
        }
        float thr = bestMargin * 0.85f;
        for (uint32_t p = lo; p <= hi; p++) {
          uint8_t v; float m;
          if (checkByte(p, v, m) && m >= thr) {
            bytePos = p; byteVal = v; have = true;
            break;
          }
        }
        if (!have) { readIdx = hi + 1; break; }
      }

      if (!have) break;

      // --- байт принят ---
      synced = true;
      nextBytePos = (float)bytePos + 10.0f * rx.bitLen;
      readIdx = bytePos + 1;

      lastSoundMs = millis();
      if (byteDump.length() < 180) {
        char ch = (byteVal >= 32 && byteVal <= 126) ? (char)byteVal : '.';
        char buf[12];
        snprintf(buf, sizeof(buf), " %02X(%c)", byteVal, ch);
        byteDump += buf;
      }

      switch (rxState) {
        case WAIT_SYNC:
          if (byteVal == SYNC_BYTE) {
            rxState = WAIT_SEQ;
          } else if (byteVal == SYNC_ACK || byteVal == SYNC_NAK) {
            ctrlType = byteVal;
            rxState = CTRL_SEQ;
          }
          break;

        case WAIT_SEQ:
          rxSeq = byteVal;
          rxState = WAIT_LEN;
          break;

        case WAIT_LEN: {
          rxLenFlags = byteVal;
          bool more = (byteVal & 0x80) != 0;
          uint8_t lenVal = byteVal & 0x7F;
          if (lenVal > 0 && lenVal <= MAX_PAYLOAD) {
            expectedLen = lenVal;
            expectMore = more;
            rxIdx = 0;
            rxState = READ_PAYLOAD;
          } else {
            pendingCtrlType = SYNC_NAK;
            pendingCtrlSeq = expectedSeq;
            rxState = WAIT_SYNC;
          }
          break;
        }

        case READ_PAYLOAD:
          rxBuf[rxIdx++] = byteVal;
          if (rxIdx >= expectedLen) rxState = READ_CRC;
          break;

        case READ_CRC: {
          uint8_t crcCalc = calcFrameCRC8(rxSeq, rxLenFlags, rxBuf, expectedLen);
          if (crcCalc == byteVal) {
            if (rxSeq == 0) {
              // Начало нового сообщения — сбрасываем незавершённый буфер
              rxMsgBuf = "";
              expectedSeq = 0;
            }
            if (rxSeq == expectedSeq) {
              if (rxMsgBuf.length() + expectedLen <= MAX_MESSAGE_BYTES) {
                rxBuf[expectedLen] = '\0';
                rxMsgBuf += (char*)rxBuf;
                expectedSeq = (uint8_t)(rxSeq + 1);
                if (!expectMore) {
                  char* rxCopy = strdup(rxMsgBuf.c_str());
                  if (rxCopy != NULL) {
                    if (xQueueSend(audioToBtQueue, &rxCopy, 0) != pdTRUE) free(rxCopy);
                  }
                  rxMsgBuf = "";
                  expectedSeq = 0;
                }
                pendingCtrlType = SYNC_ACK;
                pendingCtrlSeq = rxSeq;
              } else {
                rxMsgBuf = "";
                expectedSeq = 0;
                pendingCtrlType = SYNC_NAK;
                pendingCtrlSeq = 0;
              }
            } else if (expectedSeq != 0 && rxSeq == (uint8_t)(expectedSeq - 1)) {
              // Дубликат уже принятого фрагмента (наш ACK потерялся)
              pendingCtrlType = SYNC_ACK;
              pendingCtrlSeq = rxSeq;
            } else {
              pendingCtrlType = SYNC_NAK;
              pendingCtrlSeq = expectedSeq;
            }
          } else {
            pendingCtrlType = SYNC_NAK;
            pendingCtrlSeq = expectedSeq;
          }
          rxState = WAIT_SYNC;
          break;
        }

        case CTRL_SEQ:
          ctrlSeq = byteVal;
          rxState = CTRL_CRC;
          break;

        case CTRL_CRC: {
          if (calcCRC8(&ctrlSeq, 1) == byteVal && txWaitingAck && txHasCur) {
            if (ctrlType == SYNC_ACK && ctrlSeq == txCur.seq) {
              bool wasLast = !txCur.more;
              free(txCur.data);
              txCur.data = NULL;
              txHasCur = false;
              txWaitingAck = false;
              if (wasLast) sendStatusToPhone("OK:SENT");
            } else if (ctrlType == SYNC_NAK && ctrlSeq == txCur.seq) {
              txWaitingAck = false;
              txNextAttemptMs = millis() + random(150, 450);
              sendDebugToPhone("ARQ:NAK seq=" + String(ctrlSeq));
            }
          }
          rxState = WAIT_SYNC;
          break;
        }
      }
    }
  }
}

// ================= ОБРАБОТКА КОМАНД =================
void handleCommand(String cmd) {
  cmd.trim();
  if (cmd.length() == 0) return;

  if (cmd == "PING") {
    SerialBT.println("PONG");
  }
  else if (cmd == "CMD:DEBUG=1") {
    debugMode = true;
    SerialBT.println("OK:DEBUG=ON");
  }
  else if (cmd == "CMD:DEBUG=0") {
    debugMode = false;
    SerialBT.println("OK:DEBUG=OFF");
  }
  else if (cmd == "CMD:MODE=SETUP") {
    setupMode = true;
    SerialBT.println("OK:MODE=SETUP");
  } 
  else if (cmd == "CMD:MODE=WORK") {
    setupMode = false;
    testToneActive = false;
    SerialBT.println("OK:MODE=WORK");
  } 
  else if (cmd == "CMD:TONE=1") {
    testToneActive = true;
    SerialBT.println("OK:TONE=ON");
  } 
  else if (cmd == "CMD:TONE=0") {
    testToneActive = false;
    SerialBT.println("OK:TONE=OFF");
  } 
  else if (cmd.startsWith("CMD:VOL=")) {
    int vol = cmd.substring(8).toInt();
    dacVolume = constrain(vol, 10, 127);
    prefs.putUChar("vol", dacVolume);
    SerialBT.println("OK:VOL=" + String(dacVolume));
  }
  else if (cmd.startsWith("CMD:BAUD=")) {
    int b = cmd.substring(9).toInt();
    if (b != BAUD_300 && b != BAUD_600) {
      SerialBT.println("ERR:BAUD (" + String(modemBaud) + ")");
      return;
    }
    prefs.putUShort("baud", (uint16_t)b);
    if ((uint16_t)b != modemBaud) {
      pendingBaud = (uint16_t)b;
      baudChangePending = true;
    }
    SerialBT.println("OK:BAUD=" + String(b));
  }
  else if (cmd == "CMD:BAUD?") {
    SerialBT.println("BAUD=" + String(modemBaud));
  }
  else {
    if (cmd.startsWith("DATA:")) cmd = cmd.substring(5);
    size_t total = cmd.length();
    if (total == 0) return;
    if (total > MAX_MESSAGE_BYTES) {
      SerialBT.println("ERR:TOO_LONG");
      return;
    }
    size_t chunks = (total + MAX_PAYLOAD - 1) / MAX_PAYLOAD;
    if (uxQueueSpacesAvailable(btToAudioQueue) < chunks) {
      SerialBT.println("ERR:BUSY");
      return;
    }
    const uint8_t* raw = (const uint8_t*)cmd.c_str();
    uint8_t seq = 0;
    for (size_t off = 0; off < total; off += MAX_PAYLOAD) {
      size_t len = total - off;
      if (len > MAX_PAYLOAD) len = MAX_PAYLOAD;
      bool more = (off + len) < total;
      uint8_t* copy = (uint8_t*)malloc(len);
      if (copy == NULL) {
        SerialBT.println("ERR:NO_MEM");
        break;
      }
      memcpy(copy, raw + off, len);
      TxPacket pkt = { copy, (uint8_t)len, seq, more };
      seq++;
      if (xQueueSend(btToAudioQueue, &pkt, 0) != pdTRUE) {
        free(copy);
        SerialBT.println("ERR:BUSY");
        break;
      }
    }
  }
}

// ================= ИНИЦИАЛИЗАЦИЯ =================
void setup() {
  Serial.begin(115200);
  delay(500);

  pinMode(RGB_LED_PIN, OUTPUT);
  setLedColor(0, 0, 50);

  pinMode(DAC_TX_PIN, OUTPUT);
  dacWrite(DAC_TX_PIN, 128);

  initContinuousAdc();

  // Автокалибровка нуля из DMA
  uint8_t calBuf[256];
  uint32_t calRead = 0;
  int32_t sum = 0;
  int count = 0;
  uint32_t calStart = millis();
  while (count < 200 && (millis() - calStart < 200)) {
    if (adc_continuous_read(adcHandle, calBuf, sizeof(calBuf), &calRead, 20) == ESP_OK) {
      for (uint32_t i = 0; i < calRead && count < 200; i += SOC_ADC_DIGI_RESULT_BYTES) {
        adc_digi_output_data_t *p = (adc_digi_output_data_t *)&calBuf[i];
        sum += p->type1.data;
        count++;
      }
    }
  }
  if (count > 0) adcZeroOffset = sum / count;

  prefs.begin("modem", false);
  dacVolume = prefs.getUChar("vol", 45);
  uint16_t savedBaud = prefs.getUShort("baud", DEFAULT_BAUD);
  if (savedBaud != BAUD_300 && savedBaud != BAUD_600) savedBaud = DEFAULT_BAUD;
  modemBaud = savedBaud;
  txSamplesBit = TX_SAMPLE_RATE / (int)modemBaud;

  btToAudioQueue = xQueueCreate(BT_TX_QUEUE_LEN, sizeof(TxPacket));
  audioToBtQueue = xQueueCreate(10, sizeof(char*));
  debugToBtQueue = xQueueCreate(10, sizeof(char*));

  SerialBT.begin("ESP32-AudioModem");

  // Приоритет 5 — выше loopTask (приоритет 1, ядро 1): иначе на каждом
  // кванте времени планировщика (10 мс) DSP-задача вытеснялась на ~1 мс,
  // ЦАП замирал и сигнал ESP32→ПК рвался. На 300 бод это маскировалось
  // (бит 3.3 мс), на 600 бод (бит 1.67 мс) провал 1 мс ломал приём.
  // Чтобы loopTask не голодал (команды, LED), DSP отдаёт процессор при
  // паузах и периодически в режиме тестового тона (см. testToneActive).
  xTaskCreatePinnedToCore(audioDspTask, "AudioDSP", 8192, NULL, 5, NULL, 1);
}

// ================= ОСНОВНОЙ ЦИКЛ (ЯДРО 0) =================
void loop() {
  if (SerialBT.available()) {
    handleCommand(SerialBT.readStringUntil('\n'));
  }

  if (Serial.available()) {
    handleCommand(Serial.readStringUntil('\n'));
  }

  char* rxFromPcPtr = NULL;
  if (xQueueReceive(audioToBtQueue, &rxFromPcPtr, 0) == pdTRUE) {
    if (rxFromPcPtr != NULL) {
      setLedColor(40, 40, 40);
      if (SerialBT.hasClient()) {
        SerialBT.print("RECV:");
        SerialBT.println(rxFromPcPtr);
      }
      free(rxFromPcPtr);
      delay(40);
    }
  }

  char* dbgPtr = NULL;
  if (xQueueReceive(debugToBtQueue, &dbgPtr, 0) == pdTRUE) {
    if (dbgPtr != NULL) {
      if (SerialBT.hasClient()) {
        SerialBT.println(dbgPtr);
      }
      free(dbgPtr);
    }
  }

  static uint32_t lastLedUpdate = 0;
  if (millis() - lastLedUpdate > 200) {
    lastLedUpdate = millis();

    if (setupMode) {
      if (peakAmplitude > 1600) {
        setLedColor(50, 0, 0);
      } else if (peakAmplitude > 250) {
        setLedColor(0, 50, 0);
      } else if (peakAmplitude > 60) {
        setLedColor(40, 30, 0);
      } else {
        setLedColor(30, 0, 40);
      }
      peakAmplitude = 0;
    } else {
      if (SerialBT.hasClient()) {
        setLedColor(0, 30, 0);
      }
    }
  }

  // Плавное «дыхание» синим, пока нет подключения по Bluetooth
  static uint32_t lastPulseUpdate = 0;
  if (!setupMode && !SerialBT.hasClient() && millis() - lastPulseUpdate >= 20) {
    lastPulseUpdate = millis();
    float ph = (float)(millis() % 2000) / 2000.0f * 2.0f * (float)PI;
    float v = (1.0f - cosf(ph)) * 0.5f;   // 0..1, период 2 с
    uint8_t b = (uint8_t)(v * 60.0f);
    setLedColor(0, 0, b);
  }

  // Отдаём процессор: без блокировки loop() (приоритет 1) вытесняет
  // audioDspTask на каждом кванте (10 мс) — в TX-сигнале появлялся
  // провал ~1 мс, который рвал приём на 600 бод.
  vTaskDelay(1);
}
