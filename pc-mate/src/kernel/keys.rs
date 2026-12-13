// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Stable content-derived identifiers.
//!
//! Equal inputs always produce the same id, so a replayed trigger maps onto the same work_item and a
//! restarted process recognizes work it already did.

use sha2::{Digest, Sha256};

/// A 32-hex-character digest over the given values.
///
/// The values are joined with a separator that cannot appear in a digest input, so two different
/// value lists cannot collide by concatenation.
pub fn key(values: &[&str]) -> String {
    let mut hasher = Sha256::new();
    for value in values {
        hasher.update(value.len().to_be_bytes());
        hasher.update(value.as_bytes());
    }
    hex::encode(&hasher.finalize()[..16])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_same_values_always_produce_the_same_id() {
        assert_eq!(
            key(&["work_item", "judgement-1"]),
            key(&["work_item", "judgement-1"])
        );
        assert_ne!(
            key(&["work_item", "judgement-1"]),
            key(&["work_item", "judgement-2"])
        );
    }

    #[test]
    fn a_split_cannot_impersonate_another_list() {
        // Without a length prefix, ["ab", "c"] and ["a", "bc"] would hash the same bytes.
        assert_ne!(key(&["ab", "c"]), key(&["a", "bc"]));
    }

    #[test]
    fn an_id_is_thirty_two_hex_characters() {
        let id = key(&["x"]);
        assert_eq!(id.len(), 32);
        assert!(id.chars().all(|ch| ch.is_ascii_hexdigit()));
    }
}
