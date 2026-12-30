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
#define BAUD_RATE      300   // Скорость передачи (бод)

// Передатчик (TX -> ПК): 12 000 Гц -> 40 сэмплов на бит
#define TX_SAMPLE_RATE 12000
#define TX_SAMPLES_BIT (TX_SAMPLE_RATE / BAUD_RATE) // 40

// Приемник (RX <- ПК): аппаратный DMA на 20 000 Гц
#define RX_SAMPLE_RATE 20000
#define RX_TRIM        8     // 8 сэмплов с краев
#define RX_CORE        50    // 50 сэмплов = 2.5 мс -> 3 периода 1200 Гц (5..7 переходов) и 6 периодов 2400 Гц (11..13 переходов)

const float freqSpace = 1200.0; // Логический "0"
const float freqMark  = 2400.0; // Логическая "1"
uint8_t dacVolume = 45;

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

  for (int i = 0; i < TX_SAMPLES_BIT; i++) {
    while ((int32_t)(micros() - nextSampleUs) < 0) {}

    txSampleTick++;
    nextSampleUs += (txSampleTick % 3 == 0) ? 84 : 83;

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

// ================= ZERO-CROSSING ДЕМОДУЛЯТОР (С АВТОЦЕНТРИРОВАНИЕМ ОКНА) =================
inline int countZeroCrossings(const int16_t* samples, int n) {
  int32_t sum = 0;
  int16_t minV = 32767, maxV = -32768;
  for (int i = 0; i < n; i++) {
    int16_t s = samples[i];
    sum += s;
    if (s < minV) minV = s;
    if (s > maxV) maxV = s;
  }

  // Если размах сигнала в окне меньше 550 (при полезном сигнале ~1200) — это тишина!
  if ((maxV - minV) < 550) return -1;

  int16_t localCenter = (int16_t)(sum / n);
  int crossings = 0;
  int8_t lastSign = 0;
  const int16_t HYST = 25;

  for (int i = 0; i < n; i++) {
    int16_t v = samples[i] - localCenter;
    if (v > HYST) {
      if (lastSign == -1) crossings++;
      lastSign = 1;
    } else if (v < -HYST) {
      if (lastSign == 1) crossings++;
      lastSign = -1;
    }
  }
  return crossings;
}

void audioDspTask(void* pvParameters) {
  const int FRAME_SAMPLES = 667; // 10 бит при 20 000 Гц
  const int SEARCH_STEP = 3;
  const int BUF_SIZE = 2048;
  const int BUF_MASK = BUF_SIZE - 1;

  int16_t ringBuf[BUF_SIZE];
  uint32_t writeIdx = 0;
  uint32_t readIdx = 0;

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
  int16_t slice[RX_CORE];

  auto getCrossingsAt = [&](uint32_t startPos) -> int {
    for (int i = 0; i < RX_CORE; i++) {
      slice[i] = ringBuf[(startPos + i) & BUF_MASK];
    }
    return countZeroCrossings(slice, RX_CORE);
  };

  auto flushRxPath = [&]() {
    while (adc_continuous_read(adcHandle, dmaRaw, sizeof(dmaRaw), &bytesRead, 0) == ESP_OK) {}
    writeIdx = readIdx = 0;
    byteDump = "";
    burstPeak = 0;
    rxState = WAIT_SYNC;
  };

  while (true) {
    if (testToneActive) {
      sendAudioBit(0, toneNextSampleUs);
      while (adc_continuous_read(adcHandle, dmaRaw, sizeof(dmaRaw), &bytesRead, 0) == ESP_OK) {}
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
    if (!txHasCur && !txWaitingAck && !setupMode && !testToneActive) {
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
      readIdx = writeIdx - FRAME_SAMPLES;
    }

    // 5. Поиск старт-бита и декодирование по пересечениям нуля
    while (!setupMode && pendingCtrlType == 0 &&
           (writeIdx - readIdx) >= (uint32_t)(FRAME_SAMPLES + 20)) {
      int zcStart = getCrossingsAt(readIdx + RX_TRIM);

      if (zcStart >= 4 && zcStart <= 8) {
        uint32_t alignedPos = readIdx + 5;
        int zcCheck = getCrossingsAt(alignedPos + RX_TRIM);

        if (zcCheck >= 4 && zcCheck <= 8) {
          uint8_t byteVal = 0;
          bool valid = true;
          int zcLog[10];
          zcLog[0] = zcCheck;

          for (int b = 0; b < 8; b++) {
            uint32_t bitOffset = ((b + 1) * 200 + 1) / 3;
            int zc = getCrossingsAt(alignedPos + bitOffset + RX_TRIM);
            zcLog[b + 1] = zc;
            if (zc < 3 || zc > 22) {
              valid = false;
            }
            if (zc >= 9) {
              byteVal |= (1 << b);
            }
          }

          int zcStop = getCrossingsAt(alignedPos + 600 + RX_TRIM);
          zcLog[9] = zcStop;

          if (valid && zcStop >= 9 && zcStop <= 22) {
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

            readIdx = alignedPos + FRAME_SAMPLES - 18;
            continue;
          } else if (rxState == WAIT_LEN) {
            if (byteDump.indexOf("ERR_LEN") == -1) {
              byteDump += " ERR_LEN[";
              for (int k = 0; k < 10; k++) {
                byteDump += String(zcLog[k]) + (k < 9 ? "," : "");
              }
              byteDump += "]";
            }
          }
        }
      }

      readIdx += SEARCH_STEP;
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

  btToAudioQueue = xQueueCreate(BT_TX_QUEUE_LEN, sizeof(TxPacket));
  audioToBtQueue = xQueueCreate(10, sizeof(char*));
  debugToBtQueue = xQueueCreate(10, sizeof(char*));

  SerialBT.begin("ESP32-AudioModem");

  xTaskCreatePinnedToCore(audioDspTask, "AudioDSP", 8192, NULL, 1, NULL, 1);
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
      } else {
        static bool blink = false;
        blink = !blink;
        setLedColor(0, 0, blink ? 40 : 0);
      }
    }
  }
}
