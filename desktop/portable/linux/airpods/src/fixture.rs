// Derived from Hex by Christopher Langton. MIT. See licenses/Christopher-Langton-MIT.txt.
use super::*;
use crate::BdAddr;
use crate::aap::{DOAP_MODE_OFF, DOAP_MODE_ON, HANDSHAKE, SET_SPECIFIC_FEATURES};
use crate::att::DOAP_UUIDS;
use crate::l2cap::{MAX_SDU_BYTES, Recv, poll_channels};
use std::sync::Mutex;
use std::time::Instant;

const SPEECH_0B8: [u8; 80] = [
    184, 178, 142, 42, 94, 233, 168, 120, 163, 55, 85, 111, 22, 172, 159, 108, 22, 114, 215, 192,
    53, 123, 157, 96, 34, 72, 91, 54, 61, 231, 176, 161, 180, 185, 65, 57, 98, 140, 140, 202, 88,
    225, 105, 219, 2, 176, 245, 183, 201, 78, 128, 28, 173, 17, 188, 68, 109, 139, 154, 85, 251,
    253, 147, 178, 226, 39, 130, 176, 141, 55, 182, 253, 115, 152, 186, 121, 55, 247, 185, 173,
];

fn recv_blocking(ch: &Channel) -> Vec<u8> {
    let (_w_tx, w_rx) = Channel::pair().unwrap();
    let mut buf = [0_u8; MAX_SDU_BYTES];
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        let _ = poll_channels(
            None,
            Some((ch, false)),
            None,
            &w_rx,
            Some(Duration::from_millis(50)),
        );
        match ch.recv(&mut buf) {
            Recv::Pdu(n) => return buf[..n].to_vec(),
            Recv::WouldBlock if Instant::now() < deadline => continue,
            other => panic!("unexpected mock recv: {other:?}"),
        }
    }
}

fn build_send_data_ntf(pkt_seq: u8, start_frame: u16, count: u16) -> Vec<u8> {
    let mut pdu = vec![0x1b, 0x0d, 0x00, 0x01, 0x00, pkt_seq, 0x00, 0x00];
    for i in 0..count {
        let [lo, hi] = (start_frame + i).to_le_bytes();
        pdu.extend_from_slice(&[0x80, 0xc0, lo, hi, SPEECH_0B8.len() as u8]);
        pdu.extend_from_slice(&SPEECH_0B8);
    }
    let decl_len = (pdu.len() - 8) as u16;
    pdu[6..8].copy_from_slice(&decl_len.to_le_bytes());
    pdu
}

#[test]
fn end_to_end_mock_airpods_arms_and_delivers_preroll_burst() {
    let (aap_host, aap_bud) = Channel::pair().unwrap();
    let (att_host, att_bud) = Channel::pair().unwrap();
    let pair_slot = Arc::new(Mutex::new(Some((aap_host, att_host))));
    let slot_for_dial = pair_slot.clone();
    let dialer: Dialer = Arc::new(move |_| {
        slot_for_dial
            .lock()
            .unwrap()
            .take()
            .ok_or(DialError::Refused)
    });

    let bud_thread = thread::spawn(move || {
        assert_eq!(recv_blocking(&aap_bud), HANDSHAKE);
        aap_bud.send(&[0x01, 0x00, 0x04, 0x00, 0x00, 0x00]).unwrap();
        assert_eq!(recv_blocking(&aap_bud), SET_SPECIFIC_FEATURES);
        aap_bud
            .send(&[0x04, 0x00, 0x04, 0x00, 0x2b, 0x00, 0xd7, 0x00])
            .unwrap();
        let _req_ntf = recv_blocking(&aap_bud);

        assert_eq!(
            recv_blocking(&att_bud),
            [0x08, 0x01, 0x00, 0xff, 0xff, 0x03, 0x28]
        );
        att_bud.send(&[0x02, 0x17, 0x00]).unwrap();
        assert_eq!(recv_blocking(&att_bud), [0x01, 0x02, 0x00, 0x00, 0x06]);
        let handles = [
            (0x0002_u16, 0x02_u8, 0x0003_u16, DOAP_UUIDS[0]),
            (0x0004, 0x04, 0x0005, DOAP_UUIDS[1]),
            (0x0006, 0x14, 0x0007, DOAP_UUIDS[2]),
            (0x0009, 0x14, 0x000a, DOAP_UUIDS[3]),
            (0x000c, 0x10, 0x000d, DOAP_UUIDS[4]),
            (0x000f, 0x14, 0x0010, DOAP_UUIDS[5]),
        ];
        let mut rsp = vec![0x09, 21];
        for (d, p, v, u) in handles {
            rsp.extend_from_slice(&d.to_le_bytes());
            rsp.push(p);
            rsp.extend_from_slice(&v.to_le_bytes());
            rsp.extend_from_slice(&u);
        }
        att_bud.send(&rsp).unwrap();
        assert_eq!(
            recv_blocking(&att_bud),
            [0x08, 0x10, 0x00, 0xff, 0xff, 0x03, 0x28]
        );
        att_bud.send(&[0x01, 0x08, 0x10, 0x00, 0x0a]).unwrap();

        let _find = recv_blocking(&att_bud);
        att_bud
            .send(&[
                0x05, 0x01, 0x08, 0x00, 0x02, 0x29, 0x0b, 0x00, 0x02, 0x29, 0x0e, 0x00, 0x02, 0x29,
                0x11, 0x00, 0x02, 0x29,
            ])
            .unwrap();
        for cccd in [0x0008_u16, 0x000b, 0x000e, 0x0011] {
            let [lo, hi] = cccd.to_le_bytes();
            assert_eq!(recv_blocking(&att_bud), [0x12, lo, hi, 0x01, 0x00]);
            att_bud.send(&[0x13]).unwrap();
        }

        assert_eq!(recv_blocking(&att_bud), [0x0a, 0x03, 0x00]);
        att_bud
            .send(&[0x0b, 0x01, 0x01, 0x00, 0x04, 0x07, 0x02, 0x01, 0x01])
            .unwrap();
        assert_eq!(
            recv_blocking(&att_bud),
            [0x52, 0x05, 0x00, 0x01, 0x01, 0x00, 0x07]
        );
        // The command arrives before arming completes. No idle OFF cycle.
        assert_eq!(recv_blocking(&aap_bud), DOAP_MODE_ON);
        let mode_on_at = Instant::now();
        assert_eq!(recv_blocking(&att_bud), [0x52, 0x07, 0x00, 0x01, 0x00]);
        assert!(mode_on_at.elapsed() >= Duration::from_millis(80));

        att_bud
            .send(&[
                0x1b, 0x10, 0x00, 0x01, 0x00, 0x02, 0x08, 0, 0, 0x80, 0xbf, 0, 0, 0, 0,
            ])
            .unwrap();
        let (mut pkt, mut fseq) = (0_u8, 0_u16);
        for _ in 0..12 {
            att_bud.send(&build_send_data_ntf(pkt, fseq, 5)).unwrap();
            pkt += 1;
            fseq += 5;
        }
        att_bud.send(&build_send_data_ntf(pkt, fseq, 2)).unwrap();
        pkt += 1;
        fseq += 2;
        att_bud.send(&build_send_data_ntf(pkt, fseq, 1)).unwrap();
        pkt += 1;
        fseq += 1;
        att_bud
            .send(&[0x1b, 0x10, 0x00, 0x01, 0x00, 0x06, 0x01, 0x02])
            .unwrap();
        att_bud.send(&build_send_data_ntf(pkt, fseq, 1)).unwrap();

        assert_eq!(
            recv_blocking(&att_bud),
            [0x52, 0x0a, 0x00, 0x01, 0x00, 0x00]
        );
        att_bud
            .send(&[0x1b, 0x10, 0x00, 0x01, 0x00, 0x03, 0x00])
            .unwrap();
        assert_eq!(recv_blocking(&aap_bud), DOAP_MODE_OFF);
    });

    let target = TargetDevice::new(BdAddr::parse("AA:BB:CC:DD:EE:FF").unwrap(), "AirPods Pro");
    let started = Take::start(target, Connector::Mock(dialer)).unwrap();
    let (burst_pcm, _burst_through) = started.chunks.recv_timeout(Duration::from_secs(3)).unwrap();
    assert_eq!(burst_pcm.len(), 63 * 320);

    assert!(burst_pcm.iter().any(|sample| sample.abs() > 1e-5));
    let (live_pcm, _) = started.chunks.recv_timeout(Duration::from_secs(2)).unwrap();
    assert_eq!(live_pcm.len(), 320);

    started.finish();
    bud_thread.join().unwrap();
}
