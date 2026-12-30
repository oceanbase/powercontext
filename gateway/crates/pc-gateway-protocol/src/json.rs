// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

use serde::de::{Deserialize, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use serde_json::{map::Entry, Map, Value};
use std::{collections::BTreeSet, fmt};

// Compact deltas showed lower single-stream throughput with eager decoding.
// Keep the validation pass for large events too, so a late duplicate cannot
// force a full tree allocation. These bounds do not limit accepted input.
pub(crate) const SINGLE_PASS_BYTES: std::ops::RangeInclusive<usize> = 129..=4096;

/// Build the event while checking decoded keys, before any duplicate can overwrite a value.
pub(crate) fn unambiguous_value(bytes: &[u8]) -> Option<Value> {
    if !SINGLE_PASS_BYTES.contains(&bytes.len()) {
        serde_json::from_slice::<UniqueKeys>(bytes).ok()?;
        return serde_json::from_slice(bytes).ok();
    }
    serde_json::from_slice::<UniqueValue>(bytes)
        .ok()
        .map(|v| v.0)
}

struct UniqueValue(Value);

impl<'de> Deserialize<'de> for UniqueValue {
    fn deserialize<D: Deserializer<'de>>(decoder: D) -> Result<Self, D::Error> {
        decoder.deserialize_any(UniqueVisitor).map(UniqueValue)
    }
}

struct UniqueVisitor;

impl<'de> Visitor<'de> for UniqueVisitor {
    type Value = Value;

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("JSON without duplicate object keys")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Value, M::Error> {
        let mut object = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            // With raw_value enabled, serde_json::Value interprets this first key
            // as a wrapper around encoded JSON. Later occurrences are ordinary fields.
            if object.is_empty() && key == "$serde_json::private::RawValue" {
                let raw = map.next_value::<String>()?;
                return serde_json::from_str(&raw).map_err(M::Error::custom);
            }
            match object.entry(key) {
                Entry::Occupied(_) => return Err(M::Error::custom("duplicate JSON key")),
                Entry::Vacant(slot) => {
                    slot.insert(map.next_value::<UniqueValue>()?.0);
                }
            }
        }
        Ok(Value::Object(object))
    }

    fn visit_seq<S: SeqAccess<'de>>(self, mut sequence: S) -> Result<Value, S::Error> {
        let mut values = Vec::new();
        while let Some(value) = sequence.next_element::<UniqueValue>()? {
            values.push(value.0);
        }
        Ok(Value::Array(values))
    }

    fn visit_bool<E: Error>(self, value: bool) -> Result<Value, E> {
        Ok(value.into())
    }

    fn visit_i64<E: Error>(self, value: i64) -> Result<Value, E> {
        Ok(value.into())
    }

    fn visit_u64<E: Error>(self, value: u64) -> Result<Value, E> {
        Ok(value.into())
    }

    fn visit_f64<E: Error>(self, value: f64) -> Result<Value, E> {
        Ok(value.into())
    }

    fn visit_str<E: Error>(self, value: &str) -> Result<Value, E> {
        Ok(value.into())
    }

    fn visit_unit<E: Error>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
}

struct UniqueKeys;

impl<'de> Deserialize<'de> for UniqueKeys {
    fn deserialize<D: Deserializer<'de>>(decoder: D) -> Result<Self, D::Error> {
        decoder.deserialize_any(UniqueKeys).map(|()| UniqueKeys)
    }
}

impl<'de> Visitor<'de> for UniqueKeys {
    type Value = ();

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("JSON without duplicate object keys")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<(), M::Error> {
        let mut keys = BTreeSet::new();
        while let Some(key) = map.next_key::<String>()? {
            if !keys.insert(key) {
                return Err(M::Error::custom("duplicate JSON key"));
            }
            map.next_value::<UniqueKeys>()?;
        }
        Ok(())
    }

    fn visit_seq<S: SeqAccess<'de>>(self, mut sequence: S) -> Result<(), S::Error> {
        while sequence.next_element::<UniqueKeys>()?.is_some() {}
        Ok(())
    }

    fn visit_bool<E: Error>(self, _: bool) -> Result<(), E> {
        Ok(())
    }
    fn visit_i64<E: Error>(self, _: i64) -> Result<(), E> {
        Ok(())
    }
    fn visit_u64<E: Error>(self, _: u64) -> Result<(), E> {
        Ok(())
    }
    fn visit_f64<E: Error>(self, _: f64) -> Result<(), E> {
        Ok(())
    }
    fn visit_str<E: Error>(self, _: &str) -> Result<(), E> {
        Ok(())
    }
    fn visit_unit<E: Error>(self) -> Result<(), E> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::unambiguous_value;
    use serde_json::Value;

    #[test]
    fn rejects_escaped_duplicates_inside_arrays_and_trailing_values() {
        assert!(
            unambiguous_value(br#"{"choices":[{"delta":{"text":"a","te\u0078t":"b"}}]}"#).is_none()
        );
        assert!(unambiguous_value(br#"{"id":1} {"id":2}"#).is_none());
    }

    #[test]
    fn large_events_preserve_text_and_reject_late_escaped_duplicates() {
        let text = "江河奔流".repeat(1024);
        let valid = format!(r#"{{"delta":"{text}"}}"#);
        assert_eq!(unambiguous_value(valid.as_bytes()).unwrap()["delta"], text);
        let invalid = format!(r#"{{"delta":"{text}","d\u0065lta":false}}"#);
        assert!(unambiguous_value(invalid.as_bytes()).is_none());
    }

    #[test]
    fn preserves_raw_value_decoding_at_any_depth() {
        for input in [
            r#"{"$serde_json::private::RawValue":"1"}"#,
            r#"[{"\u0024serde_json::private::RawValue":"[true,null]"}]"#,
            r#"{"a":1,"$serde_json::private::RawValue":"1"}"#,
            r#"{"$serde_json::private::RawValue":"1","extra":2}"#,
            r#"{"$serde_json::private::RawValue":1}"#,
            r#"{"$serde_json::private::RawValue":"invalid"}"#,
        ] {
            let input = format!("{input:256}");
            assert_eq!(
                unambiguous_value(input.as_bytes()),
                serde_json::from_str::<Value>(&input).ok()
            );
        }
    }
}
