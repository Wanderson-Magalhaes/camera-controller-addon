//! `bcc-udp-h264-v2`, byte-for-byte identical to the add-on's `video_stream.py`.
//!
//! Header (big endian, 28 bytes, authenticated but not secret):
//! `"BV" | version u8 (2) | flags u8 | epoch u32 | frame_id u32 | index u16 |
//!  data_count u16 | frame_size u32 | pts_us u64`, then the AES-256-GCM sealed
//! payload (<= 1200 bytes) and its 16-byte tag. Parity fragments carry the XOR
//! of one group of 8 plaintext data fragments, sealed the same way.
//! Nonce: `epoch u32 | frame_id u32 | index u16 | parity u8 | 0`.

use aes_gcm::aead::{AeadInOut, KeyInit};
use aes_gcm::{Aes256Gcm, Nonce};

pub const PROTOCOL_ID: &str = "bcc-udp-h264-v2";
pub const VERSION: u8 = 2;
pub const HEADER_SIZE: usize = 28;
pub const TAG_SIZE: usize = 16;
pub const MAX_PAYLOAD: usize = 1200;
pub const PARITY_GROUP: usize = 8;
pub const FLAG_KEYFRAME: u8 = 0x01;
pub const FLAG_PARITY: u8 = 0x02;
pub const ECHO_SIZE: usize = 16;

/// Session cipher: the key from the add-on plus a random epoch for this process.
pub struct Sealer {
    cipher: Aes256Gcm,
    pub epoch: u32,
}

impl Sealer {
    pub fn new(key: &[u8; 32], epoch: u32) -> Self {
        Self { cipher: Aes256Gcm::new(key.into()), epoch }
    }

    pub fn with_random_epoch(key: &[u8; 32]) -> Self {
        let mut bytes = [0u8; 4];
        let _ = getrandom::fill(&mut bytes);
        Self::new(key, u32::from_be_bytes(bytes))
    }

    fn nonce(&self, frame_id: u32, index: u16, parity: bool) -> [u8; 12] {
        let mut n = [0u8; 12];
        n[0..4].copy_from_slice(&self.epoch.to_be_bytes());
        n[4..8].copy_from_slice(&frame_id.to_be_bytes());
        n[8..10].copy_from_slice(&index.to_be_bytes());
        n[10] = parity as u8;
        n
    }

    #[allow(clippy::too_many_arguments)]
    fn packet(&self, flags: u8, frame_id: u32, index: u16, count: u16, size: u32, pts_us: u64, plaintext: &[u8]) -> Vec<u8> {
        let mut packet = Vec::with_capacity(HEADER_SIZE + plaintext.len() + TAG_SIZE);
        packet.extend_from_slice(b"BV");
        packet.push(VERSION);
        packet.push(flags);
        packet.extend_from_slice(&self.epoch.to_be_bytes());
        packet.extend_from_slice(&frame_id.to_be_bytes());
        packet.extend_from_slice(&index.to_be_bytes());
        packet.extend_from_slice(&count.to_be_bytes());
        packet.extend_from_slice(&size.to_be_bytes());
        packet.extend_from_slice(&pts_us.to_be_bytes());
        packet.extend_from_slice(plaintext);
        let nonce = Nonce::from(self.nonce(frame_id, index, flags & FLAG_PARITY != 0));
        let (header, body) = packet.split_at_mut(HEADER_SIZE);
        let tag = self
            .cipher
            .encrypt_inout_detached(&nonce, header, body.into())
            .expect("AES-GCM input within limits");
        packet.extend_from_slice(&tag);
        packet
    }

    /// Split one Annex-B access unit into sealed datagrams, each group's parity
    /// right after the group (same order as Python's `interleave_parity(packetize(...))`).
    pub fn packetize(&self, access_unit: &[u8], frame_id: u32, keyframe: bool, pts_us: u64) -> Vec<Vec<u8>> {
        let size = access_unit.len();
        if size == 0 {
            return Vec::new();
        }
        let count = size.div_ceil(MAX_PAYLOAD);
        assert!(count <= u16::MAX as usize, "access unit too large");
        let flags = if keyframe { FLAG_KEYFRAME } else { 0 };
        let mut packets = Vec::with_capacity(count + count.div_ceil(PARITY_GROUP));
        for (group, chunks) in access_unit.chunks(MAX_PAYLOAD * PARITY_GROUP).enumerate() {
            let mut parity = [0u8; MAX_PAYLOAD];
            for (offset, chunk) in chunks.chunks(MAX_PAYLOAD).enumerate() {
                let index = group * PARITY_GROUP + offset;
                packets.push(self.packet(flags, frame_id, index as u16, count as u16, size as u32, pts_us, chunk));
                for (p, b) in parity.iter_mut().zip(chunk) {
                    *p ^= b;
                }
            }
            packets.push(self.packet(flags | FLAG_PARITY, frame_id, group as u16, count as u16, size as u32, pts_us, &parity));
        }
        packets
    }
}

/// Parse a 64-hex-digit key from the add-on.
pub fn parse_key(hex: &str) -> Option<[u8; 32]> {
    if hex.len() != 64 {
        return None;
    }
    let mut key = [0u8; 32];
    for (i, byte) in key.iter_mut().enumerate() {
        *byte = u8::from_str_radix(hex.get(i * 2..i * 2 + 2)?, 16).ok()?;
    }
    Some(key)
}

/// Phone echo: `"BE" | version | 0 | pts_us u64 | receive_to_render_us u32`.
pub fn parse_echo(data: &[u8]) -> Option<(u64, u32)> {
    if data.len() < ECHO_SIZE || &data[0..2] != b"BE" || data[2] != VERSION {
        return None;
    }
    let pts = u64::from_be_bytes(data[4..12].try_into().ok()?);
    let phone = u32::from_be_bytes(data[12..16].try_into().ok()?);
    Some((pts, phone))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fnv1a(data: &[u8]) -> u64 {
        let mut h: u64 = 0xcbf29ce484222325;
        for b in data {
            h = (h ^ *b as u64).wrapping_mul(0x100000001b3);
        }
        h
    }

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
    }

    #[test]
    fn matches_python_packetizer_byte_for_byte() {
        // Golden values from video_stream.interleave_parity(packetize(payload, 42, True, 123,
        // AesGcm(bytes(range(32))), 0x01020304), 17).
        let key: [u8; 32] = core::array::from_fn(|i| i as u8);
        let payload: Vec<u8> = (0..20000u32).map(|i| ((i * 7) & 0xFF) as u8).collect();
        let packets = Sealer::new(&key, 0x01020304).packetize(&payload, 42, true, 123);
        let blob: Vec<u8> = packets.concat();
        assert_eq!(packets.len(), 20);
        assert_eq!(blob.len(), 24480);
        assert_eq!(fnv1a(&blob), 0x50d85aa19406669f);
    }

    #[test]
    fn aes_gcm_matches_nist_test_case_16() {
        let key: [u8; 32] = unhex("feffe9928665731c6d6a8f9467308308feffe9928665731c6d6a8f9467308308").try_into().unwrap();
        let nonce: [u8; 12] = unhex("cafebabefacedbaddecaf888").try_into().unwrap();
        let mut data = unhex("d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a721c3c0c95956809532fcf0e2449a6b525b16aedf5aa0de657ba637b39");
        let aad = unhex("feedfacedeadbeeffeedfacedeadbeefabaddad2");
        let tag = Aes256Gcm::new((&key).into()).encrypt_inout_detached(&Nonce::from(nonce), &aad, data.as_mut_slice().into()).unwrap();
        assert_eq!(data, unhex("522dc1f099567d07f47f37a32a84427d643a8cdcbfe5c0c97598a2bd2555d1aa8cb08e48590dbb3da7b08b1056828838c5f61e6393ba7a0abcc9f662"));
        assert_eq!(tag.as_slice(), unhex("76fc6ece0f4e1768cddf8853bb2d551b").as_slice());
    }

    #[test]
    fn parses_key_and_echo() {
        assert_eq!(parse_key(&"00".repeat(32)), Some([0u8; 32]));
        assert_eq!(parse_key("abc"), None);
        let echo = [0x42, 0x45, 0x02, 0x00, 0, 0, 0, 0, 0x07, 0x5b, 0xcd, 0x15, 0x00, 0x00, 0x10, 0xe1];
        assert_eq!(parse_echo(&echo), Some((123456789, 4321)));
        assert_eq!(parse_echo(&echo[..10]), None);
    }
}
