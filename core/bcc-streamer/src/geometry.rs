//! Output geometry, ported from stream_server.py so native and Python streams match.

/// Crop inside the capture area plus the encoded size.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Geometry {
    pub crop_left: i32,
    pub crop_top: i32,
    pub crop_width: i32,
    pub crop_height: i32,
    pub output_width: i32,
    pub output_height: i32,
}

/// `_calculate_width_fill_geometry`: centred aspect crop, downscale only.
pub fn width_fill(source_w: i32, source_h: i32, client_w: i32, client_h: i32, max_long_edge: i32) -> Option<Geometry> {
    if source_w.min(source_h).min(client_w).min(client_h) <= 0 {
        return None;
    }
    let source_aspect = source_w as f64 / source_h as f64;
    let client_aspect = client_w as f64 / client_h as f64;
    let (mut left, mut top, mut cw, mut ch) = (0, 0, source_w, source_h);
    if (source_aspect - client_aspect).abs() >= 0.01 {
        if source_aspect > client_aspect {
            cw = ((source_h as f64 * client_aspect) as i32).clamp(1, source_w);
            left = ((source_w - cw) / 2).max(0);
        } else {
            ch = ((source_w as f64 / client_aspect) as i32).clamp(1, source_h);
            top = ((source_h - ch) / 2).max(0);
        }
    }
    let mut scale = 1.0f64.min(client_w as f64 / cw as f64).min(client_h as f64 / ch as f64);
    if max_long_edge > 0 {
        scale = scale.min(max_long_edge as f64 / cw.max(ch) as f64);
    }
    let ow = ((cw as f64 * scale).round() as i32).clamp(1, cw);
    let oh = ((ch as f64 * scale).round() as i32).clamp(1, ch);
    Some(Geometry { crop_left: left, crop_top: top, crop_width: cw, crop_height: ch, output_width: ow, output_height: oh })
}

/// `_calculate_stream_resolution` for `contain`: whole area, long edge limited.
pub fn contain(source_w: i32, source_h: i32, max_long_edge: i32) -> Geometry {
    let (mut ow, mut oh) = (source_w, source_h);
    let long = source_w.max(source_h);
    if max_long_edge > 0 && long > max_long_edge {
        let scale = max_long_edge as f64 / long as f64;
        ow = ((source_w as f64 * scale).round() as i32).max(1);
        oh = ((source_h as f64 * scale).round() as i32).max(1);
    }
    Geometry { crop_left: 0, crop_top: 0, crop_width: source_w, crop_height: source_h, output_width: ow, output_height: oh }
}

/// Encoders need even dimensions for 4:2:0.
pub fn even(mut g: Geometry) -> Geometry {
    g.output_width = (g.output_width & !1).max(2);
    g.output_height = (g.output_height & !1).max(2);
    g
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn width_fill_matches_python() {
        // Values from stream_server._calculate_width_fill_geometry.
        assert_eq!(
            width_fill(1782, 1000, 2340, 1080, 1920),
            Some(Geometry { crop_left: 0, crop_top: 89, crop_width: 1782, crop_height: 822, output_width: 1782, output_height: 822 })
        );
        assert_eq!(
            width_fill(1280, 720, 640, 640, 1920),
            Some(Geometry { crop_left: 280, crop_top: 0, crop_width: 720, crop_height: 720, output_width: 640, output_height: 640 })
        );
        assert_eq!(width_fill(0, 720, 640, 640, 1920), None);
    }

    #[test]
    fn contain_limits_long_edge() {
        assert_eq!(contain(3840, 2160, 1920).output_width, 1920);
        assert_eq!(contain(3840, 2160, 1920).output_height, 1080);
        assert_eq!(contain(1280, 720, 1920).output_width, 1280);
    }
}
