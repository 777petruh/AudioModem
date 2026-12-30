package com.audiomodem.spp;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;

import org.junit.Test;

import java.nio.charset.StandardCharsets;
import java.util.List;

public class ProtocolTest {

    @Test
    public void crc8MatchesEsp32Table() {
        // Значение из прошивки: CRC8(SEQ=0x01) полином 0x07
        // 0x01 -> 0x07 (один бит: 1<<3 ^ ... проверяется расчётом)
        assertEquals(0x07, ModemProtocol.crc8(new byte[]{0x01}, 0, 1));
        // Известный вектор CRC-8/SMBUS: "123456789" -> 0xF4
        byte[] check = "123456789".getBytes(StandardCharsets.US_ASCII);
        assertEquals(0xF4, ModemProtocol.crc8(check, 0, check.length));
    }

    @Test
    public void controlFrameLayout() {
        byte[] ack = ModemProtocol.buildControlFrame(ModemProtocol.SYNC_ACK, 3);
        assertArrayEquals(new byte[]{
                0x55, 0x55, (byte) 0xD6, 0x03, (byte) ModemProtocol.crc8(new byte[]{0x03}, 0, 1)
        }, ack);
    }

    @Test
    public void dataFrameLayout() {
        byte[] payload = "Привет".getBytes(StandardCharsets.UTF_8);
        byte[] frame = ModemProtocol.buildDataFrame(2, true, payload);
        assertEquals(6 + 3 + payload.length + 1, frame.length);
        for (int i = 0; i < 6; i++) assertEquals(0x55, frame[i]);
        assertEquals(ModemProtocol.SYNC_BYTE, frame[6] & 0xFF);
        assertEquals(2, frame[7] & 0xFF);
        assertEquals(payload.length | 0x80, frame[8] & 0xFF);
        assertEquals(ModemProtocol.frameCrc8(2, payload.length | 0x80, payload, 0, payload.length),
                frame[frame.length - 1] & 0xFF);
    }

    @Test
    public void splitChunksCapsAt120BytesAndMessageAt8192() {
        byte[] data = new byte[300];
        List<byte[]> chunks = ModemProtocol.splitChunks(data);
        assertEquals(3, chunks.size());
        assertEquals(120, chunks.get(0).length);
        assertEquals(120, chunks.get(1).length);
        assertEquals(60, chunks.get(2).length);

        List<byte[]> big = ModemProtocol.splitChunks(new byte[9000]);
        assertEquals(8192 / 120 + (8192 % 120 == 0 ? 0 : 1), big.size());
    }

    @Test
    public void volumeClamped() {
        assertEquals(10, ModemProtocol.clampVolume(0));
        assertEquals(127, ModemProtocol.clampVolume(999));
        assertEquals(45, ModemProtocol.clampVolume(45));
    }

    @Test
    public void sharedTextDropsLinks() {
        assertEquals("Заголовок статьи", SharedTextUtil.stripLinks("Заголовок статьи\nhttps://example.com/news/123"));
        assertEquals("Заголовок", SharedTextUtil.stripLinks("Заголовок https://youtu.be/abc123"));
        assertEquals("Только текст", SharedTextUtil.stripLinks("https://example.com/a www.example.org/b Только текст"));
        assertEquals("", SharedTextUtil.stripLinks("https://example.com/only-link"));
        // Дробные числа и домены без пути не считаются ссылками
        assertEquals("Цена 6.78/шт у GSMArena.com", SharedTextUtil.stripLinks("Цена 6.78/шт у GSMArena.com"));
    }

    @Test
    public void normalizeReplacesLineBreaks() {
        assertEquals("строка1 строка2", ModemService.normalizeForWire("строка1\nстрока2"));
        assertEquals("строка1 строка2", ModemService.normalizeForWire("строка1\r\n\r\nстрока2"));
        assertEquals("a b c", ModemService.normalizeForWire("  a\n b\n\nc  "));
        assertEquals("", ModemService.normalizeForWire("\n\n"));
    }

    @Test
    public void compressionRoundTripAndOnlyWhenSmaller() {
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < 20; i++) sb.append("Проверка сжатия текста. ");
        String text = sb.toString().trim();
        String packed = TextCompression.compress(text);
        org.junit.Assert.assertTrue(packed.startsWith(TextCompression.PREFIX));
        org.junit.Assert.assertTrue(packed.length() < text.getBytes(StandardCharsets.UTF_8).length);
        assertEquals(text, TextCompression.decompress(packed));

        // Короткие и несжимаемые строки не трогаем
        assertEquals("коротко", TextCompression.compress("коротко"));
        assertEquals("обычный текст", TextCompression.decompress("обычный текст"));
        // Битый маркер — возвращается как есть
        assertEquals("~Z1:!!!", TextCompression.decompress("~Z1:!!!"));
    }

    @Test
    public void decompressMatchesPythonZlibVector() {
        // Вектор сформирован в Python (pc_modem.compress_text) для строки "Привет, мир! " * 10
        String text = ("Привет, мир! " ).repeat(10).trim();
        String pythonVector = "~Z1:eNq7MP9iw4UdFzZd2HqxSUfhwp4LOy42KCpcGA6iAK2Fh6k=";
        assertEquals(text, TextCompression.decompress(pythonVector));
        // Обратное направление: сжатие Java читает Python
        assertEquals(pythonVector, TextCompression.compress(text));
    }
}
