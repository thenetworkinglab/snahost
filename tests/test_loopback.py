# SPDX-License-Identifier: GPL-3.0-or-later
"""Loopback tests: a simulated PS/2 (PU 2.0 with one 3270 LU) talks to the
fake host over an in-memory 'wire'.  Run:  python3 -m unittest -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from snahost import ds3270, llc, query, sna                # noqa: E402
from snahost.host import Config, Host                      # noqa: E402
from snahost.sna import PIU, RH, TH                        # noqa: E402

HOST_MAC = llc.parse_mac("02:00:00:00:37:45")
PC_MAC = llc.parse_mac("02:00:00:00:00:70")


def _qr(qcode, body_hex):
    body = bytes.fromhex(body_hex)
    return (len(body) + 4).to_bytes(2, "big") + bytes([0x81, qcode]) + body


# A made-up Query Reply in the shape a colour 3270 emulator sends (NOT
# captured from OS/2 CM): 24x80 default, 43x80 alternate, 7 colours,
# highlighting, graphic escape, DFT file transfer.
SAMPLE_QUERY_REPLY = bytes([0x88]) + b"".join([
    _qr(0x80, "8081858687889 5a6".replace(" ", "")),
    _qr(0x81, "01000050001801000a02e50002006f090c0780"),
    _qr(0x85, "8200090c0000000007001000 02b90025".replace(" ", "")),
    _qr(0x86, "0008 00f4 f1f1 f2f2 f3f3 f4f4 f5f5 f6f6 f7f7".replace(" ", "")),
    _qr(0x87, "05 00f0 f1f1 f2f2 f4f4 f8f8".replace(" ", "")),
    _qr(0x88, "000102"),
    _qr(0x95, "0000 0800 0800 0100".replace(" ", "")),
    _qr(0xA6, "0000 0b01 00 0050 0018 0050 002b".replace(" ", "")),
])


class FakePC:
    """Plays OS/2 Communications Manager: TEST, XID0, accepts everything."""

    def __init__(self, wire_to_host, clock, host_mac=HOST_MAC, encap="802.3"):
        self.to_host = wire_to_host
        self.host_mac = host_mac
        self.encap = encap
        self.link = llc.LinkStation(PC_MAC, host_mac, 0x04, 0x04,
                                    wire_to_host.append, clock, name="pc")
        self.link.encap = encap
        self.link.on_data = self._on_data
        # bind_policy(daf, oaf, odai) -> sense code to reject with, or None
        # to accept.  None policy accepts anything.
        self.bind_policy = None
        self.actlu_rsp_ru = None             # override RSP(ACTLU) contents
        self.lulu = (0x02, 0x01, False)      # (DAF', OAF', ODAI) as host sends
        self.binds_seen = []
        self.u_responses = []
        self.requests = []
        self.screens = []
        self.chain = bytearray()
        self.snf = 0
        self.bind_rus = []
        self.reject_ext_bind = None          # sense for a BIND with PSERVIC X'80'
        self.query_reply = SAMPLE_QUERY_REPLY  # None: ignore the query
        self.query_sense = None              # -RSP the query with this
        self.refuse_out_of_turn = False      # -RSP 081B, as OS/2 CM does
        self.buffer = ds3270.ScreenBuffer()  # the 3270 presentation space
        self.raw_streams = []                # every complete outbound chain
        self.host_may_send = True            # HDX flip-flop direction
        self.violations = []                 # host data sent without direction

    def send_u(self, ctrl, dsap, info=b""):
        f = llc.Frame(dst=self.host_mac, src=PC_MAC, dsap=dsap, ssap=0x04,
                      response=False, kind="U", ctrl=ctrl, pf=True, info=info,
                      encap=self.encap)
        self.to_host.append(llc.build(f))

    def receive(self, raw):
        f = llc.parse(raw)
        assert f.src == self.host_mac, "host answered from %s" % f.src.hex()
        assert f.encap == self.encap, "host answered in %s" % f.encap
        if f.kind == "U" and f.ctrl in (llc.U_TEST, llc.U_XID):
            self.u_responses.append(f)
        else:
            self.link.receive(f)

    def _on_data(self, data):
        piu = PIU(TH.decode(data), RH.decode(data[6:9]), data[9:])
        if piu.rh.response:
            return
        assert len(piu.ru) <= 256, "RU exceeds BIND RUSIZES: %d" % len(piu.ru)
        if piu.rh.cat == sna.CAT_FMD and not piu.rh.fi:
            if piu.rh.bci:
                self.chain = bytearray()
            self.chain += piu.ru
            if piu.rh.eci:
                if self.chain[:1] == bytes([query.CMD_WSF]):
                    self.requests.append("WSF")
                    if piu.rh.cdi:
                        self.host_may_send = False
                    self._answer_query(piu)
                    return
                self.requests.append("data")
                stream = bytes(self.chain)
                self.raw_streams.append(stream)
                if (piu.th.daf, piu.th.oaf) == (self.lulu[0], self.lulu[1]):
                    if not self.host_may_send:
                        self.violations.append(stream)
                        if self.refuse_out_of_turn:
                            self.link.send_data(sna.negative_response(
                                piu, 0x081B0000).encode())
                            return
                    if piu.rh.cdi:
                        self.host_may_send = False
                self.buffer.apply(stream)
                self.screens.append(self.buffer.text())
        else:
            self.requests.append(sna.ru_name(piu.rh, piu.ru))
        if self.requests[-1] == "BIND":
            got = (piu.th.daf, piu.th.oaf, piu.th.odai)
            self.binds_seen.append(got)
            self.bind_rus.append(piu.ru)
            sense = self.bind_policy(*got) if self.bind_policy else None
            if sense is None and piu.ru[15] & 0x80:
                sense = self.reject_ext_bind
            if sense is not None:
                self.link.send_data(sna.negative_response(piu, sense).encode())
                return
            self.lulu = got
        if self.requests[-1] == "ACTLU" and self.actlu_rsp_ru is not None:
            rsp = sna.positive_response(piu)
            rsp.ru = self.actlu_rsp_ru
            self.link.send_data(rsp.encode())
            return
        if piu.rh.wants_response:
            self.link.send_data(sna.positive_response(piu).encode())

    def _answer_query(self, piu):
        if self.query_sense is not None:
            self.link.send_data(sna.negative_response(
                piu, self.query_sense).encode())
            return
        if self.query_reply is None:
            return
        data = self.query_reply                  # chained, 100-byte RUs
        daf, oaf, odai = self.lulu
        for i in range(0, len(data), 100):
            self.snf += 1
            last = i + 100 >= len(data)
            rh = RH(cat=sna.CAT_FMD, dr1=True, eri=True, bci=(i == 0),
                    eci=last, cdi=last)
            self.link.send_data(PIU(TH(daf=oaf, oaf=daf, snf=self.snf,
                                       odai=odai), rh,
                                    data[i:i + 100]).encode())
        self.host_may_send = True

    def type_enter(self, text, field_addr=20 * 80 + 7, aid=0x7D):
        ru = (bytes([aid]) + ds3270.enc_addr(field_addr + len(text))
              + bytes([ds3270.SBA]) + ds3270.enc_addr(field_addr)
              + text.encode("cp037"))
        self._send_lulu(ru)

    def press(self, aid):
        self._send_lulu(bytes([aid]) + ds3270.enc_addr(0))

    def notify(self, cap):
        """LU -> SSCP NOTIFY with vector X'0C' (secondary LU capability)."""
        self.snf += 1
        th = TH(daf=0x00, oaf=0x02, snf=self.snf)
        rh = RH(cat=sna.CAT_FMD, fi=True, dr1=True)
        ru = bytes.fromhex("810620") + bytes([0x0C, 0x06, cap, 0, 1, 0, 0, 0])
        self.link.send_data(PIU(th, rh, ru).encode())

    def _send_lulu(self, ru):
        self.host_may_send = True
        self.snf += 1
        daf, oaf, odai = self.lulu               # answer with the pair mirrored
        th = TH(daf=oaf, oaf=daf, snf=self.snf, odai=odai)
        rh = RH(cat=sna.CAT_FMD, dr1=True, eri=True, cdi=True)
        self.link.send_data(PIU(th, rh, ru).encode())


class Rig:
    def __init__(self, cfg=None, drop=None, host_macs=HOST_MAC,
                 pc_dials=HOST_MAC, encap="802.3"):
        self.now = [0.0]
        clock = lambda: self.now[0]          # noqa: E731
        self.to_host, self.to_pc = [], []
        self.host = Host(host_macs, self.to_pc.append, clock, cfg or Config())
        self.pc = FakePC(self.to_host, clock, host_mac=pc_dials, encap=encap)
        self.drop = drop            # predicate(raw) -> True to lose a frame

    def pump(self, max_rounds=500):
        for _ in range(max_rounds):
            if not self.to_host and not self.to_pc:
                return
            while self.to_host:
                self.host.on_frame(self.to_host.pop(0))
            while self.to_pc:
                raw = self.to_pc.pop(0)
                if self.drop and self.drop(raw):
                    continue
                self.pc.receive(raw)
        raise AssertionError("wire never went quiet")

    def advance(self, seconds, step=0.1):
        t = 0.0
        while t < seconds:
            self.now[0] += step
            t += step
            self.host.tick()
            self.pc.link.tick()
            self.pump()

    def bring_up(self):
        self.pc.send_u(llc.U_TEST, 0x00)
        self.pump()
        self.pc.send_u(llc.U_XID, 0x04, sna.build_xid0(2, 0x05D, 0x12345))
        self.pump()
        self.advance(1.5)


class IplTests(unittest.TestCase):
    def test_reipl_reactivates_everything(self):
        rig = Rig()
        rig.bring_up()
        n = len(rig.pc.requests)
        self.assertEqual(rig.host.reipl(), 1)
        rig.pump()
        rig.advance(1.0)
        self.assertEqual(rig.pc.requests[n:],
                         ["UNBIND", "DACTLU", "DACTPU", "ACTPU", "ACTLU",
                          "BIND", "SDT", "data"])
        pu = next(iter(rig.host.pus.values()))
        self.assertEqual((pu.state, pu.lus[2].state), ("ACTIVE", "DATA"))
        self.assertEqual(rig.host.reipl(), 1)       # and again

    def test_unanswered_dactpu_times_out(self):
        rig = Rig()
        rig.bring_up()
        answer = rig.pc.link.on_data

        def ignore_dactpu(data):                    # a PC that never answers
            if data[9:11] == sna.DACTPU:
                rig.pc.requests.append("DACTPU (ignored)")
                return
            answer(data)
        rig.pc.link.on_data = ignore_dactpu
        n = len(rig.pc.requests)
        rig.host.reipl()
        rig.pump()
        rig.advance(2.0)
        self.assertEqual(rig.pc.requests[n:],
                         ["UNBIND", "DACTLU", "DACTPU (ignored)"])
        rig.advance(4.0)                            # past IPL_WAIT
        self.assertEqual(rig.pc.requests[n + 3:n + 5], ["ACTPU", "ACTLU"])

    def test_no_pu_no_ipl(self):
        self.assertEqual(Rig().host.reipl(), 0)


class BusyTests(unittest.TestCase):
    """A partner that says RNR (busy) part way through a long chain, and
    doesn't say RR by itself when it's ready: it is polled every T1, so
    the rest of the chain goes out in a second or so, not after the 30 s
    inactivity poll."""

    def test_busy_partner_is_polled(self):
        now = [0.0]
        sent = []
        st = llc.LinkStation(HOST_MAC, PC_MAC, 0x04, 0x04, sent.append,
                             lambda: now[0], window=2)

        def got(**kw):
            st.receive(llc.Frame(dst=HOST_MAC, src=PC_MAC, dsap=4, ssap=4,
                                 **kw))

        def frames():
            out = [llc.parse(b) for b in sent]
            sent.clear()
            return out

        got(response=False, kind="U", ctrl=llc.U_SABME, pf=True)
        frames()
        for i in range(5):
            st.send_data(bytes([i]))
        self.assertEqual([f.ns for f in frames() if f.kind == "I"], [0, 1])
        got(response=True, kind="S", ctrl=llc.S_RNR, nr=2)   # busy
        self.assertEqual(frames(), [])
        now[0] += 1.5
        st.tick()
        poll = frames()
        self.assertEqual([(f.kind, f.ctrl, f.pf) for f in poll],
                         [("S", llc.S_RR, True)])
        got(response=True, kind="S", ctrl=llc.S_RNR, pf=True, nr=2)
        self.assertEqual([f for f in frames() if f.kind == "I"], [])
        now[0] += 1.5
        st.tick()                                            # still polling
        self.assertEqual(len(frames()), 1)
        got(response=True, kind="S", ctrl=llc.S_RR, pf=True, nr=2)
        self.assertEqual([f.ns for f in frames() if f.kind == "I"], [2, 3])
        self.assertTrue(st.up)


class CodecTests(unittest.TestCase):
    def test_address_roundtrip(self):
        for a in (0, 1, 79, 80, 1919, 4095):
            self.assertEqual(ds3270.dec_addr(ds3270.enc_addr(a)), a)
        self.assertEqual(ds3270.enc_addr(0), b"\x40\x40")
        self.assertEqual(ds3270.enc_addr(80), b"\xc1\x50")

    def test_rh_classics(self):
        self.assertEqual(sna.sc_rh().encode(), bytes.fromhex("6b8000"))
        rsp = sna.positive_response(PIU(TH(0, 0, 1, True), sna.sc_rh(),
                                        sna.ACTPU_COLD))
        self.assertEqual(rsp.rh.encode(), bytes.fromhex("eb8000"))
        self.assertEqual(rsp.th.encode(), bytes.fromhex("2d0000000001"))
        self.assertEqual(RH(dr1=True, eri=True, cdi=True, bbi=True).encode(),
                         bytes.fromhex("0390a0"))

    def test_llc_roundtrip(self):
        for f in (llc.Frame(HOST_MAC, PC_MAC, 4, 4, False, "I", ns=5, nr=9,
                            info=b"abc"),
                  llc.Frame(HOST_MAC, PC_MAC, 4, 4, True, "S", ctrl=llc.S_RR,
                            nr=127, pf=True),
                  llc.Frame(HOST_MAC, PC_MAC, 0, 4, False, "U",
                            ctrl=llc.U_XID, pf=True, info=b"\x02\x00\x05\xd0\x00\x01")):
            g = llc.parse(llc.build(f))
            self.assertEqual((g.kind, g.ctrl, g.ns, g.nr, g.pf, g.response,
                              g.info, g.dsap, g.ssap),
                             (f.kind, f.ctrl, f.ns, f.nr, f.pf, f.response,
                              f.info, f.dsap, f.ssap))

    def test_80d5_roundtrip_and_endianness(self):
        for encap in ("80d5be", "80d5le"):
            f = llc.Frame(HOST_MAC, PC_MAC, 4, 4, False, "I", ns=3, nr=4,
                          info=b"\x2c\x00\x02\x01\x00\x01" + b"x" * 20,
                          encap=encap)
            raw = llc.build(f)
            self.assertEqual(raw[12:14], b"\x80\xd5")
            self.assertEqual(len(raw), 60)               # padded
            g = llc.parse(raw)
            self.assertEqual((g.encap, g.ns, g.nr, g.info),
                             (encap, 3, 4, f.info))       # padding stripped
        # a TEST with no info: length 3, big-endian 0003 vs little 0300
        be = bytes.fromhex("4000eca20080" "0000c0000070" "80d5" "0003" "00"
                           "0004f3") + b"\0" * 37
        self.assertEqual(llc.parse(be).encap, "80d5be")
        le = bytes.fromhex("4000eca20080" "0000c0000070" "80d5" "0300" "00"
                           "0004f3") + b"\0" * 37
        self.assertEqual(llc.parse(le).encap, "80d5le")
        self.assertEqual(llc.parse(le).ctrl, llc.U_TEST)

    def test_xid_describe(self):
        d = sna.describe_xid(sna.build_xid0(2, 0x05D, 0x12345))
        self.assertIn("IDBLK=05D IDNUM=12345", d)

    def test_bitswap(self):
        self.assertEqual(llc.bitswap_mac(bytes.fromhex("08005a123456")),
                         bytes.fromhex("10005a482c6a"))

    def test_ibm_etherand_help_example(self):
        self.assertEqual(llc.nibble_reverse_mac(bytes.fromhex("46982C8BA713")),
                         bytes.fromhex("2691431D5E8C"))

    def test_cm_address_readings(self):
        got = [m.hex() for _, m in
               llc.cm_address_readings(bytes.fromhex("4000ECA20080"))]
        self.assertEqual(got, ["4000eca20080", "020037450001", "200073540010"])


class SessionTests(unittest.TestCase):
    def test_full_session(self):
        rig = Rig()
        rig.bring_up()
        kinds = [f.ctrl for f in rig.pc.u_responses]
        self.assertEqual(kinds, [llc.U_TEST, llc.U_XID])
        self.assertTrue(rig.pc.link.up)
        self.assertEqual(rig.pc.requests[:4], ["ACTPU", "ACTLU", "BIND", "SDT"])
        self.assertIn("SNAHOST", rig.pc.screens[-1])
        self.assertIn("LU 02", rig.pc.screens[-1])

        rig.pc.type_enter("time")
        rig.pump()
        self.assertIn("It is", rig.pc.screens[-1])

        rig.pc.type_enter("who")
        rig.pump()
        self.assertIn("IDBLK=05D IDNUM=12345", rig.pc.screens[-1])

        rig.pc.press(0xF3)                     # PF3 = logoff
        rig.pump()
        self.assertEqual(rig.pc.requests[-1], "UNBIND")

    def test_pc_sends_sabme(self):
        rig = Rig(Config(sabme="wait"))
        rig.pc.send_u(llc.U_XID, 0x04, sna.build_xid0(2, 0x05D, 1))
        rig.pump()
        rig.advance(1.0)
        self.assertFalse(rig.pc.link.up)       # host waited
        rig.pc.link.connect()
        rig.pump()
        self.assertTrue(rig.pc.link.up)
        self.assertIn("SNAHOST", rig.pc.screens[-1])

    def test_pu20_xid_gets_sabme_at_once(self):
        # IBM Personal Communications 4.0 (PU 2.0, XID0 node type 2,
        # IDBLK 061) repeats its XID every ~54 ms until the host sends SABME.
        rig = Rig()
        rig.pc.send_u(llc.U_XID, 0x04, bytes.fromhex("020606100000"))
        rig.pump()
        self.assertTrue(rig.pc.link.up)
        self.assertIn("ACTPU", rig.pc.requests)

    def test_repeated_xids_do_not_delay_sabme(self):
        rig = Rig()
        xid = sna.build_xid0(1, 0x05D, 1)          # not a PU 2.0: timer path
        for _ in range(40):                         # 2 s of XIDs, 50 ms apart
            rig.pc.send_u(llc.U_XID, 0x04, xid)
            rig.advance(0.05, step=0.05)
            if rig.pc.link.up:
                break
        self.assertTrue(rig.pc.link.up)
        self.assertLessEqual(rig.now[0], 1.3)

    def test_lost_iframe_recovered(self):
        dropped = []

        def drop_first_iframe(raw):
            f = llc.parse(raw)
            if f.kind == "I" and not dropped:
                dropped.append(f)
                return True
            return False

        rig = Rig(drop=drop_first_iframe)
        rig.bring_up()
        self.assertEqual(len(dropped), 1)       # ACTPU was lost once
        rig.advance(3.0)                        # T1 poll -> retransmit
        self.assertEqual(rig.pc.requests[:4], ["ACTPU", "ACTLU", "BIND", "SDT"])
        self.assertIn("SNAHOST", rig.pc.screens[-1])

    def test_answers_on_whichever_reading_cm_uses(self):
        readings = [m for _, m in
                    llc.cm_address_readings(bytes.fromhex("4000ECA20080"))]
        for dialled in readings:
            rig = Rig(host_macs=readings, pc_dials=dialled)
            rig.bring_up()
            self.assertTrue(rig.pc.link.up, dialled.hex())
            self.assertIn("SNAHOST", rig.pc.screens[-1])
            self.assertEqual(rig.host.seen_at, {dialled: rig.host.seen_at[dialled]})

    def test_full_session_over_80d5(self):
        readings = [m for _, m in
                    llc.cm_address_readings(bytes.fromhex("4000ECA20080"))]
        for encap in ("80d5be", "80d5le"):
            rig = Rig(host_macs=readings, pc_dials=readings[0], encap=encap)
            rig.bring_up()
            self.assertTrue(rig.pc.link.up, encap)
            self.assertIn("SNAHOST", rig.pc.screens[-1])
            rig.pc.type_enter("echo over eighty dee five")
            rig.pump()
            self.assertIn("over eighty dee five", rig.pc.screens[-1])

    # RSP(ACTLU) exactly as OS/2 1.3 EE CM sent it on 2026-11-24:
    # CV X'00' (max RU 256, no unsolicited SSCP requests) and CV X'0C'
    # with secondary LU capability 0001 = disabled.
    CM_ACTLU_RSP = bytes.fromhex("0d010100850000000c06010001000000")

    # XID3 exactly as OS/2 1.3 EE CM sent it (2026-11-25 00:11, 96-byte
    # version carrying CV X'22' after we answered with a null XID).
    CM_XID3 = bytes.fromhex(
        "326005d000000000b00800000000000000010b710005890000000001000e07f4d7"
        "e2f2d4f7f00e09f7c2c1c1c1c1c1c1e41028001111040e02f5f6f6f9f3f3f6f0f2"
        "f1f3f0161103130011f8f5f7f0f0f0f0f0f0f0f0f0f0f0f0f02203000000")

    def test_decode_cm_xid3(self):
        x = sna.parse_xid3(self.CM_XID3)
        self.assertEqual((x["node_type"], x["cp_name"], x["als_name"]),
                         (2, "PS2M70", "BAAAAAAU"))
        self.assertEqual((x["state"], x["role"], x["abm"], x["max_btu"],
                          x["max_iframes"], x["init_self_ok"]),
                         (2, 3, True, 1417, 1, False))
        self.assertEqual(x["errors"], ["000000"])

    def test_xid3_negotiation_like_cm(self):
        rig = Rig(encap="80d5be")
        rig.pc.send_u(llc.U_TEST, 0x00)
        rig.pc.send_u(llc.U_XID, 0x04)                  # CM opens: null XID
        rig.pump()
        rig.advance(2.0)
        self.assertFalse(rig.pc.link.up)                # no SABME yet
        self.assertEqual(rig.pc.u_responses[-1].info, b"")
        rig.pc.send_u(llc.U_XID, 0x04, self.CM_XID3)    # then its XID3
        rig.pump()
        ours = sna.parse_xid3(rig.pc.u_responses[-1].info)
        self.assertEqual((ours["node_type"], ours["state"], ours["cp_name"]),
                         (2, 1, "SNAGATE"))
        self.assertGreater(ours["nodeid"], 0x05D00000)  # we win the roles
        self.assertTrue(any(k == 0x10 for k, _ in ours["vectors"]))
        pu = list(rig.host.pus.values())[0]
        self.assertEqual(pu.link.window, 1)             # CM receives 1 I-frame
        rig.advance(1.5)
        self.assertTrue(rig.pc.link.up)
        self.assertIn("SNAHOST", rig.pc.screens[-1])

    def test_xid3_role_resolution(self):
        """Real CM flagged our 'negotiable' role (CV X'22' 001302 = byte 19
        bit 2) once it had declared itself secondary."""
        cm_secondary = bytes.fromhex(
            "325b05d000000000b00400000000000000010b410005890000000001000e07"
            "f4d7e2f2d4f7f00e09f7c2c1c1c1c1c1c1f11028001111040e02f5f6f6f9f3"
            "f3f6f0f2f1f3f0161103130011f8f5f7f0f0f0f0f0f0f0f0f0f0f0f0f0")
        self.assertEqual(sna.parse_xid3(cm_secondary)["role"], 0)
        for peer, want in ((self.CM_XID3, 1), (cm_secondary, 1)):
            rig = Rig(encap="80d5be")
            rig.pc.send_u(llc.U_XID, 0x04, peer)
            rig.pump()
            ours = sna.parse_xid3(rig.pc.u_responses[-1].info)
            self.assertEqual(ours["role"], want)          # primary
            self.assertEqual(rig.pc.u_responses[-1].info[19] & 0x30, 0x10)

    def test_primary_sends_sabme_at_once_when_cm_goes_secondary(self):
        cm_secondary = bytearray(self.CM_XID3[:-5])       # drop the CV X'22'
        cm_secondary[1] = len(cm_secondary)
        cm_secondary[9] = 0x04                            # proceeding
        cm_secondary[19] = 0x41                           # ABM, secondary
        rig = Rig(encap="80d5be")
        rig.pc.send_u(llc.U_XID, 0x04, self.CM_XID3)      # negotiable
        rig.pump()
        self.assertFalse(rig.pc.link.up)
        rig.pc.send_u(llc.U_XID, 0x04, bytes(cm_secondary))
        rig.pump()                                        # no clock advance
        self.assertTrue(rig.pc.link.up)
        self.assertIn("SNAHOST", rig.pc.screens[-1])

    def test_decode_cm_actlu_response(self):
        self.assertEqual(sna.actlu_slu_capability(self.CM_ACTLU_RSP), 0x1)
        self.assertEqual(sna.actlu_slu_capability(b"\x0d\x01"), sna.SLU_ENABLED)
        self.assertEqual(sna.notify_slu_capability(
            bytes.fromhex("8106200c0603000100000000")), sna.SLU_ENABLED)

    def test_waits_for_notify_when_lu_disabled(self):
        rig = Rig(encap="80d5be")
        rig.pc.actlu_rsp_ru = self.CM_ACTLU_RSP
        rig.bring_up()
        self.assertIn("ACTLU", rig.pc.requests)
        self.assertNotIn("BIND", rig.pc.requests)      # held back
        rig.pc.notify(0x01)                            # still disabled
        rig.pump()
        self.assertNotIn("BIND", rig.pc.requests)
        rig.pc.notify(0x03)                            # enabled
        rig.pump()
        self.assertEqual(rig.pc.binds_seen, [(0x02, 0x01, False)])
        self.assertIn("SNAHOST", rig.pc.screens[-1])
        rig.pc.type_enter("time")
        rig.pump()
        self.assertIn("It is", rig.pc.screens[-1])

    def test_xid_reply_is_valid_node_type(self):
        rig = Rig()
        rig.bring_up()
        xid = [f for f in rig.pc.u_responses if f.ctrl == llc.U_XID][0]
        self.assertEqual(xid.info[0], 0x04)          # format 0, subarea node
        rig = Rig(Config(xid="null"))
        rig.bring_up()
        xid = [f for f in rig.pc.u_responses if f.ctrl == llc.U_XID][0]
        self.assertEqual(xid.info, b"")

    def test_reactlu_while_disabled(self):
        rig = Rig(Config(reactlu=5.0))
        rig.pc.actlu_rsp_ru = self.CM_ACTLU_RSP
        rig.bring_up()
        self.assertEqual(rig.pc.requests.count("ACTLU"), 1)
        rig.advance(5.5)
        self.assertEqual(rig.pc.requests.count("DACTLU"), 1)
        self.assertEqual(rig.pc.requests.count("ACTLU"), 2)
        rig.pc.actlu_rsp_ru = None                    # now it comes up enabled
        rig.advance(5.5)
        self.assertEqual(rig.pc.requests.count("ACTLU"), 3)
        self.assertIn("BIND", rig.pc.requests)
        self.assertIn("SNAHOST", rig.pc.screens[-1])
        rig.advance(30)                               # and stops retrying
        self.assertEqual(rig.pc.requests.count("ACTLU"), 3)

    def test_reactlu_gives_up(self):
        rig = Rig(Config(reactlu=1.0, reactlu_max=3))
        rig.pc.actlu_rsp_ru = self.CM_ACTLU_RSP
        rig.bring_up()
        rig.advance(20)
        self.assertEqual(rig.pc.requests.count("ACTLU"), 4)
        self.assertNotIn("BIND", rig.pc.requests)

    def test_bind_address_probe(self):
        """The default pair, or the fallback if CM refuses the first with
        a path error."""
        for wanted in [(0x02, 0x01, False), (0x02, 0x02, False)]:
            rig = Rig(encap="80d5be")
            rig.pc.bind_policy = lambda d, o, i, w=wanted: (
                None if (d, o, i) == w else (0x80090000 if i else 0x800F0000))
            rig.bring_up()
            self.assertEqual(rig.pc.binds_seen[-1], wanted)
            self.assertIn("SNAHOST", rig.pc.screens[-1], wanted)
            rig.pc.type_enter("time")          # LU-LU traffic both ways
            rig.pump()
            self.assertIn("It is", rig.pc.screens[-1], wanted)
            self.assertEqual(rig.host.plu_found, wanted)

    def test_bind_probe_gives_up(self):
        rig = Rig()
        rig.pc.bind_policy = lambda d, o, i: 0x800F0000   # nothing works
        rig.bring_up()
        self.assertEqual(rig.pc.binds_seen, [(0x02, 0x01, False),
                                             (0x02, 0x02, False)])
        self.assertFalse(rig.pc.screens)

    def test_bind_probe_stops_on_non_path_error(self):
        rig = Rig()
        rig.pc.bind_policy = lambda d, o, i: 0x08210000   # bad BIND image
        rig.bring_up()
        self.assertEqual(len(rig.pc.binds_seen), 1)

    def test_explicit_plu_addr(self):
        rig = Rig(Config(plu_addr=0xFF))
        rig.bring_up()
        self.assertEqual(rig.pc.binds_seen, [(0x02, 0xFF, False)])
        self.assertIn("SNAHOST", rig.pc.screens[-1])
        rig = Rig(Config(plu_addr=0x01, plu_odai=True, plu_swap=True))
        rig.bring_up()
        self.assertEqual(rig.pc.binds_seen, [(0x01, 0x02, True)])
        rig.pc.type_enter("time")
        rig.pump()
        self.assertIn("It is", rig.pc.screens[-1])

    def test_chained_input(self):
        rig = Rig()
        rig.bring_up()
        ru = (bytes([0x7D]) + ds3270.enc_addr(0) + bytes([ds3270.SBA])
              + ds3270.enc_addr(1607) + ("echo " + "x" * 300).encode("cp037"))
        for n, i in enumerate(range(0, len(ru), 200)):
            rig.pc.snf += 1
            rh = RH(cat=sna.CAT_FMD, dr1=True, eri=True, bci=(i == 0),
                    eci=(i + 200 >= len(ru)), cdi=(i + 200 >= len(ru)))
            rig.pc.link.send_data(PIU(TH(rig.pc.lulu[1], rig.pc.lulu[0], rig.pc.snf, odai=rig.pc.lulu[2]), rh,
                                      ru[i:i + 200]).encode())
        rig.pump()
        self.assertIn("x" * 70, rig.pc.screens[-1])

    def test_uss_logon_plain_text(self):
        """CM shows SSCP-LU data as plain characters, so the USS message is
        plain text and the logon may come back as bare EBCDIC."""
        rig = Rig(Config(uss=True))
        rig.bring_up()
        sscp = [s for s in rig.pc.screens if "USS logon" in s][-1]
        self.assertIn("LOGON APPLID(SNAHOST)", sscp)
        self.assertNotIn("\x1d", sscp)
        rig.pc.snf += 1
        th = TH(daf=0x00, oaf=0x02, snf=rig.pc.snf)
        rh = RH(cat=sna.CAT_FMD, dr1=True)
        rig.pc.link.send_data(PIU(th, rh, "LOGON APPLID(SNAHOST)".encode(
            "cp037")).encode())
        rig.pump()
        self.assertIn("BIND", rig.pc.requests)
        self.assertIn("Session bound", rig.pc.screens[-1])

    def test_uss_logon(self):
        rig = Rig(Config(uss=True))
        rig.bring_up()
        self.assertIn("LOGON APPLID(SNAHOST)", rig.pc.screens[-1])
        self.assertNotIn("BIND", rig.pc.requests)
        # terminal types the logon on the SSCP-LU session
        rig.pc.snf += 1
        th = TH(daf=0x00, oaf=0x02, snf=rig.pc.snf)
        rh = RH(cat=sna.CAT_FMD, dr1=True)
        ru = (b"\x7d" + ds3270.enc_addr(0) + b"\x11" + ds3270.enc_addr(803)
              + "logon applid(snahost)".encode("cp037"))
        rig.pc.link.send_data(PIU(th, rh, ru).encode())
        rig.pump()
        self.assertIn("BIND", rig.pc.requests)
        self.assertIn("Session bound", rig.pc.screens[-1])


# The Query Reply OS/2 1.3 EE Communications Manager really sent (3270
# session A, model 2, VGA): no DDM reply, so no DFT file transfer.
CM_QUERY_REPLY = bytes.fromhex(
    "88001781810100005000180103e80a6b03e80a6b080e0780001b81858200080e"
    "000000000700000002b900250100f103c30136001181a600000b010000500018"
    "0050001800168186000800f4f1f1f2f2f3f3f4f4f5f5f6f6f7f7000d81870400"
    "f0f1f1f2f2f4f400078188000102000681990000000d818080818586878899a6"
    "a8")


class QueryTests(unittest.TestCase):
    def test_decode_cm_reply(self):
        caps = query.decode(CM_QUERY_REPLY)
        self.assertEqual([q for q, _ in caps.replies],
                         [0x81, 0x85, 0xA6, 0x86, 0x87, 0x88, 0x99, 0x80])
        self.assertEqual(caps.default_size, (24, 80))
        self.assertEqual(caps.alternate_size, (24, 80))
        self.assertEqual(len(caps.colors), 8)
        self.assertEqual(caps.highlights,
                         ["default", "blink", "reverse", "underscore"])
        self.assertTrue(caps.graphic_escape)
        self.assertTrue(any("LCID F1 CGCSGID 963/310" in x for x in caps.lines))
        self.assertIsNone(caps.ddm)
        self.assertEqual(caps.summary(),
                         "alt 24x80, 7 colours, blink/rev/uscore, GE yes, DFT no")

    def test_decode_sample_reply(self):
        caps = query.decode(SAMPLE_QUERY_REPLY)
        self.assertEqual(caps.default_size, (24, 80))
        self.assertEqual(caps.alternate_size, (43, 80))
        self.assertEqual(caps.usable_area, (24, 80))
        self.assertEqual(len(caps.colors), 8)           # default + 7
        self.assertIn("turquoise", caps.colors)
        self.assertIn("reverse", caps.highlights)
        self.assertTrue(caps.graphic_escape)
        self.assertEqual(caps.ddm, (0x800, 0x800))
        self.assertEqual(caps.reply_modes,
                         ["field", "extended field", "character"])
        self.assertIn("alt 43x80", caps.summary())
        self.assertIn("DFT yes", caps.summary())
        self.assertTrue(any("CGCSGID 697/37" in x for x in caps.lines))

    def test_decode_tolerates_junk(self):
        caps = query.decode(bytes([0x88]) + _qr(0x86, "08") + _qr(0x77, "01"))
        self.assertEqual(len(caps.replies), 2)
        self.assertIn("DFT no", caps.summary())

    def test_query_after_sdt(self):
        rig = Rig(Config(query=True))
        rig.bring_up()
        self.assertEqual(rig.pc.requests[:5],
                         ["ACTPU", "ACTLU", "BIND", "SDT", "WSF"])
        self.assertEqual(rig.pc.bind_rus[0][14:16], b"\x02\x80")
        self.assertIn("SNAHOST", rig.pc.screens[-1])
        self.assertIn("Terminal: alt 43x80", rig.pc.screens[-1])
        rig.pc.type_enter("who")
        rig.pump()
        self.assertIn("DFT yes", rig.pc.screens[-1])

    def test_without_query_bind_is_unchanged(self):
        rig = Rig()
        rig.bring_up()
        self.assertEqual(rig.pc.bind_rus[0][14:16], b"\x02\x00")
        self.assertNotIn("WSF", rig.pc.requests)

    def test_query_timeout(self):
        rig = Rig(Config(query=True))
        rig.pc.query_reply = None
        rig.bring_up()
        self.assertEqual(rig.pc.screens, [])
        rig.advance(6)
        self.assertIn("SNAHOST", rig.pc.screens[-1])
        rig.pc.type_enter("who")
        rig.pump()
        self.assertIn("no Query Reply", rig.pc.screens[-1])

    def test_query_refused(self):
        rig = Rig(Config(query=True))
        rig.pc.query_sense = 0x10030000
        rig.bring_up()
        self.assertIn("SNAHOST", rig.pc.screens[-1])

    def test_ext_bind_refused_falls_back(self):
        rig = Rig(Config(query=True))
        rig.pc.reject_ext_bind = 0x08210000
        rig.bring_up()
        self.assertEqual(rig.pc.requests.count("BIND"), 2)
        self.assertEqual(rig.pc.bind_rus[1][15], 0x00)
        self.assertNotIn("WSF", rig.pc.requests)
        self.assertIn("SNAHOST", rig.pc.screens[-1])


if __name__ == "__main__":
    unittest.main()
