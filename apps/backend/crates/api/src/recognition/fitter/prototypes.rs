use super::super::gallery_cache::dot;
use super::super::service::CROP_PADDING;
use anyhow::ensure;
use image::imageops::FilterType;
use image::{GrayImage, ImageFormat, RgbImage};
use std::io::Cursor;
use taphoa_recognition::crop;

pub(super) const DUPLICATE_COSINE: f32 = 0.95;

const TRAINING_CUTOUT_MAX_SIDE: u32 = 512;

#[derive(Debug, PartialEq, Eq)]
pub(super) enum Kind {
    RealMedoid,
    Centroid,
    PartialMedoid,
    MarginPrototype,
}

impl Kind {
    pub(super) fn as_str(&self) -> &'static str {
        match self {
            Self::RealMedoid => "real_medoid",
            Self::Centroid => "centroid",
            Self::PartialMedoid => "partial_medoid",
            Self::MarginPrototype => "margin_prototype",
        }
    }
}

pub(super) struct Prototype {
    pub(super) kind: Kind,
    pub(super) source_group: i16,
    pub(super) vector: Vec<f32>,
}

pub(super) struct FrameViews {
    pub(super) primary: Vec<f32>,
    pub(super) partials: Vec<Vec<f32>>,
}

pub(super) struct Fit {
    pub(super) groups: usize,
    pub(super) vectors: Vec<Prototype>,
}

impl Fit {
    pub(super) fn centroid(&self) -> &[f32] {
        &self
            .vectors
            .iter()
            .find(|p| p.kind == Kind::Centroid)
            .expect("a fit has a centroid")
            .vector
    }
}

pub(super) fn view_crops(image: &RgbImage, mask: &GrayImage, bbox: [f32; 4]) -> Vec<RgbImage> {
    let [x, y, w, h] = bbox;
    if w < 2.0 || h < 2.0 {
        return Vec::new();
    }
    let Some(primary) = crop::cutout(image, mask, bbox, CROP_PADDING)
        .filter(|view| view.width() >= 2 && view.height() >= 2)
    else {
        return Vec::new();
    };

    let mut views = vec![primary];
    // Hide opposite edges while preserving the middle of the packaging in both views.
    if w * 0.6 >= 2.0 {
        let primary_width = views[0].width();
        views.extend(
            [[x, y, w * 0.6, h], [x + w * 0.4, y, w * 0.6, h]]
                .into_iter()
                .filter_map(|partial| crop::cutout(image, mask, partial, 0.0))
                .filter(|view| view.width() >= 2 && view.height() >= 2)
                .filter(|view| view.width() < primary_width),
        );
    }
    views
}

pub(super) fn encode_training_cutout(image: &RgbImage) -> image::ImageResult<Vec<u8>> {
    let resized;
    let image = if image.width().max(image.height()) > TRAINING_CUTOUT_MAX_SIDE {
        let (width, height) = crop::fit_dimensions(image, TRAINING_CUTOUT_MAX_SIDE);
        resized = image::imageops::resize(image, width, height, FilterType::Triangle);
        &resized
    } else {
        image
    };
    let mut png = Cursor::new(Vec::new());
    image.write_to(&mut png, ImageFormat::Png)?;
    Ok(png.into_inner())
}

pub(super) fn normalize(vector: &mut [f32]) -> anyhow::Result<()> {
    let norm = vector
        .iter()
        .map(|&value| f64::from(value).powi(2))
        .sum::<f64>()
        .sqrt();
    ensure!(
        norm.is_finite() && norm > 0.0,
        "invalid recognition vector norm"
    );
    for value in vector {
        *value = (f64::from(*value) / norm) as f32;
    }
    Ok(())
}

/// Connected components under the near-duplicate relation, in capture order.
fn source_groups(frames: &[FrameViews]) -> Vec<Vec<usize>> {
    let mut labels = (0..frames.len()).collect::<Vec<_>>();
    for (i, frame) in frames.iter().enumerate() {
        for (j, other) in frames.iter().enumerate().skip(i + 1) {
            if dot(&frame.primary, &other.primary) >= DUPLICATE_COSINE {
                let low = labels[i].min(labels[j]);
                let high = labels[i].max(labels[j]);
                for label in &mut labels {
                    if *label == high {
                        *label = low;
                    }
                }
            }
        }
    }
    (0..frames.len())
        .filter_map(|group| {
            let members = labels
                .iter()
                .enumerate()
                .filter_map(|(i, &label)| (label == group).then_some(i))
                .collect::<Vec<_>>();
            (!members.is_empty()).then_some(members)
        })
        .collect()
}

pub(super) fn select_prototypes(mut frames: Vec<FrameViews>) -> anyhow::Result<Fit> {
    ensure!(
        (1..=15).contains(&frames.len()),
        "invalid number of fitting frames"
    );
    let dim = frames[0].primary.len();
    for frame in &mut frames {
        for vector in std::iter::once(&mut frame.primary).chain(&mut frame.partials) {
            ensure!(
                vector.len() == dim,
                "inconsistent fitting vector dimensions"
            );
            normalize(vector)?;
        }
    }
    let groups = source_groups(&frames);
    let group_medoids = groups
        .iter()
        .map(|members| {
            let coverage = |i: usize| {
                members
                    .iter()
                    .map(|&j| dot(&frames[i].primary, &frames[j].primary))
                    .sum::<f32>()
            };
            members
                .iter()
                .copied()
                .max_by(|&i, &j| coverage(i).total_cmp(&coverage(j)).then_with(|| j.cmp(&i)))
                .expect("source groups are nonempty")
        })
        .collect::<Vec<_>>();

    // Compare every set of four medoids across at most fifteen groups.
    // Each group contributes one vote to coverage.
    let count = groups.len().min(4);
    let similarity: Vec<Vec<_>> = group_medoids
        .iter()
        .map(|&i| {
            group_medoids
                .iter()
                .map(|&j| dot(&frames[i].primary, &frames[j].primary))
                .collect()
        })
        .collect();
    let coverage = |mask: usize| {
        similarity
            .iter()
            .map(|scores| {
                scores
                    .iter()
                    .enumerate()
                    .filter(|(group, _)| mask & (1 << group) != 0)
                    .map(|(_, &score)| score)
                    .reduce(f32::max)
                    .expect("a coverage set has at least one medoid")
            })
            .sum::<f32>()
    };
    let best = (1usize..1 << groups.len())
        .filter(|mask| mask.count_ones() as usize == count)
        .max_by(|&left, &right| {
            coverage(left)
                .total_cmp(&coverage(right))
                .then_with(|| right.cmp(&left))
        })
        .expect("at least one coverage set");
    let mut vectors = Vec::with_capacity(count + 3);
    for (group, &i) in group_medoids.iter().enumerate() {
        if best & (1 << group) != 0 {
            vectors.push(Prototype {
                kind: Kind::RealMedoid,
                source_group: group as i16,
                vector: frames[i].primary.clone(),
            });
        }
    }

    let mut centroid = vec![0.0; dim];
    for members in &groups {
        for &i in members {
            for (total, value) in centroid.iter_mut().zip(&frames[i].primary) {
                *total += *value / members.len() as f32;
            }
        }
    }
    normalize(&mut centroid)?;
    vectors.push(Prototype {
        kind: Kind::Centroid,
        source_group: 0,
        vector: centroid,
    });

    // Use the partial views of each group's real medoid so repeated frames cannot
    // outvote another group. A second partial must represent a distinct view.
    let partial_groups = group_medoids
        .iter()
        .map(|&i| &frames[i].partials)
        .collect::<Vec<_>>();
    let partials = partial_groups
        .iter()
        .enumerate()
        .flat_map(|(group, views)| views.iter().map(move |view| (group, view)))
        .collect::<Vec<_>>();
    let mut selected: Vec<&[f32]> = Vec::new();
    for _ in 0..2 {
        let coverage = |view: &[f32]| {
            partial_groups
                .iter()
                .filter_map(|views| {
                    views
                        .iter()
                        .map(|other| {
                            selected
                                .iter()
                                .map(|v| dot(v, other))
                                .fold(dot(view, other), f32::max)
                        })
                        .reduce(f32::max)
                })
                .sum::<f32>()
        };
        let Some((group, view)) = partials
            .iter()
            .copied()
            .filter(|(_, view)| selected.iter().all(|v| dot(v, view) < DUPLICATE_COSINE))
            .max_by(|(_, a), (_, b)| coverage(a).total_cmp(&coverage(b)))
        else {
            break;
        };
        selected.push(view);
        vectors.push(Prototype {
            kind: Kind::PartialMedoid,
            source_group: group as i16,
            vector: view.clone(),
        });
    }
    Ok(Fit {
        groups: groups.len(),
        vectors,
    })
}
