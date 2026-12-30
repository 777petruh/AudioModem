package com.audiomodem.spp;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public class LineParserTest {

    @Test
    public void parsesAcknowledgements() {
        assertEquals(LineEvent.Type.PONG, LineParser.parse("PONG").type);
        assertEquals(LineEvent.Type.DEBUG_ON, LineParser.parse("OK:DEBUG=ON").type);
        assertEquals(LineEvent.Type.DEBUG_OFF, LineParser.parse("OK:DEBUG=OFF").type);
        assertEquals(LineEvent.Type.MODE_SETUP, LineParser.parse("OK:MODE=SETUP").type);
        assertEquals(LineEvent.Type.MODE_WORK, LineParser.parse("OK:MODE=WORK").type);
        assertEquals(LineEvent.Type.TONE_ON, LineParser.parse("OK:TONE=ON").type);
        assertEquals(LineEvent.Type.TONE_OFF, LineParser.parse("OK:TONE=OFF").type);
        assertEquals(LineEvent.Type.TX_SENT, LineParser.parse("OK:SENT").type);
        assertEquals(LineEvent.Type.TX_FAIL, LineParser.parse("ERR:TX_FAIL").type);
        assertEquals(LineEvent.Type.BUSY, LineParser.parse("ERR:BUSY").type);
        assertEquals(LineEvent.Type.TOO_LONG, LineParser.parse("ERR:TOO_LONG").type);
    }

    @Test
    public void parsesValues() {
        LineEvent vol = LineParser.parse("OK:VOL=45");
        assertEquals(LineEvent.Type.VOLUME, vol.type);
        assertEquals(45, vol.intValue);

        LineEvent baud = LineParser.parse("OK:BAUD=600");
        assertEquals(LineEvent.Type.BAUD, baud.type);
        assertEquals(600, baud.intValue);

        LineEvent reported = LineParser.parse("BAUD=300");
        assertEquals(LineEvent.Type.BAUD, reported.type);
        assertEquals(300, reported.intValue);

        LineEvent badBaud = LineParser.parse("ERR:BAUD (300)");
        assertEquals(LineEvent.Type.BAUD_ERROR, badBaud.type);
        assertEquals(300, badBaud.intValue);
    }

    @Test
    public void parsesReceiveAndDebug() {
        LineEvent recv = LineParser.parse("RECV:Привет, мир");
        assertEquals(LineEvent.Type.RECV, recv.type);
        assertEquals("Привет, мир", recv.text);

        LineEvent bytes = LineParser.parse("BYTES: 55(.) D5(.) 01(.)");
        assertEquals(LineEvent.Type.DEBUG_BYTES, bytes.type);
        assertTrue(bytes.isDebug());

        LineEvent nak = LineParser.parse("ARQ:NAK seq=2");
        assertEquals(LineEvent.Type.ARQ_NAK, nak.type);
        assertEquals(2, nak.intValue);
        assertTrue(nak.isDebug());

        LineEvent timeout = LineParser.parse("ARQ:TIMEOUT seq=4");
        assertEquals(LineEvent.Type.ARQ_TIMEOUT, timeout.type);
        assertEquals(4, timeout.intValue);

        LineEvent noBytes = LineParser.parse("NO_BYTES PK=812 W: 1 2 3");
        assertEquals(LineEvent.Type.DEBUG_NO_BYTES, noBytes.type);
    }

    @Test
    public void stripsCarriageReturn() {
        LineEvent ev = LineParser.parse("PONG\r");
        assertEquals(LineEvent.Type.PONG, ev.type);
        assertEquals(LineEvent.Type.EMPTY, LineParser.parse("   ").type);
    }
}
