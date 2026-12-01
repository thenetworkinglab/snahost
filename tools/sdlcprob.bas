' SPDX-License-Identifier: GPL-3.0-or-later
' SDLCPROB.BAS - line probe for the IBM Multiprotocol Adapter/A in SDLC mode.
' Run under DOS with QBasic (QBASIC /RUN SDLCPROB.BAS), with the cable
' plugged in and the router's serial port configured. It raises DTR and
' RTS, then watches the clocks, received data, CTS and DCD for 10 seconds.
' On a working DCE link everything reads YES and the router shows
' DTR=up RTS=up. If it hangs after starting, the 8273 is not answering:
' check that the card is set to SDLC_1 (380h) on the reference disk.
' Register map from the Multiprotocol Adapter/A Technical Reference.
DIM Y$(1): Y$(0) = "no": Y$(1) = "YES"
B = &H380                      ' SDLC_1; use &H3A0 for SDLC_2
OUT B + 3, &H98: GOSUB Pause   ' 8255: A in, B out, C hi in / lo out
OUT B + 2, &HA: GOSUB Pause    ' C: interrupts off, no wrap, external clock
OUT B + 1, &H1F: GOSUB Pause   ' B: hold 8273 in reset
OUT B + 1, &HF: GOSUB Pause    ' B: release 8273 reset
GOSUB WaitIdle: OUT B + 8, &HA3       ' 8273 Set Port B
GOSUB WaitParm: OUT B + 9, &H5        '   DTR + RTS on
GOSUB WaitIdle: OUT B + 8, &H22       ' 8273 Read Port A
GOSUB WaitResult: R = INP(B + 9)
PRINT "8273 port A = "; HEX$(R); " (bit0 CTS, bit1 CD, bit2 DSR; 1=on)"
PRINT "Sampling 10 seconds..."
OA = 0: AA = 255: OC = 0: AC = 255: N& = 0: T! = TIMER
DO
  A = INP(B): C = INP(B + 2)
  OA = OA OR A: AA = AA AND A: OC = OC OR C: AC = AC AND C
  N& = N& + 1
LOOP UNTIL TIMER - T! > 10 OR TIMER < T!
TA = OA XOR AA: TC = OC XOR AC
PRINT N&; "samples"
PRINT "Receive clock (pin 17) toggling:  "; Y$(-((TA AND 16) > 0))
PRINT "Transmit clock (pin 15) toggling: "; Y$(-((TA AND 4) > 0))
PRINT "Receive data (pin 3) toggling:    "; Y$(-((TC AND 16) > 0))
PRINT "CTS seen on:                      "; Y$(-((AA AND 8) = 0))
PRINT "DCD seen on:                      "; Y$(-((AA AND 2) = 0))
END
WaitIdle: DO: LOOP WHILE INP(B + 8) AND 128: RETURN
WaitParm: DO: LOOP WHILE INP(B + 8) AND 32: RETURN
WaitResult: DO: LOOP UNTIL INP(B + 8) AND 16: RETURN
Pause: FOR I = 1 TO 500: NEXT: RETURN
