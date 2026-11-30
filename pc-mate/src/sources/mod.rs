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

use anyhow::Result;

use crate::config::Settings;
use crate::model::{Source, Trigger};

pub mod feishu;
pub mod github;

pub use feishu::{FeishuEventStream, FeishuSource};
pub use github::GithubSource;

pub async fn reply(settings: &Settings, trigger: &Trigger, text: &str) -> Result<Option<String>> {
    match trigger.source {
        Source::Github => {
            GithubSource::from_settings(settings)
                .reply(trigger, text)
                .await
        }
        Source::Feishu => {
            FeishuSource::from_settings(settings)
                .reply(trigger, text)
                .await
        }
    }
}
