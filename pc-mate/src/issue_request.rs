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

//! An explicit request to publish exactly the issue text supplied by a person.

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IssueRequest {
    pub title: String,
    pub body: String,
}

pub const HELP: &str =
    "请按以下格式发送完整内容：\n创建 issue\n标题：问题标题\n内容：问题背景、复现步骤或期望行为";

/// Only a standalone command line is a request. Ordinary discussion about issues must not
/// publish one, and the issue body is kept as the person wrote it rather than invented by a model.
pub fn parse(text: &str) -> Option<Result<IssueRequest, &'static str>> {
    let mut lines = text.trim().lines();
    let command = lines.next()?.trim().to_lowercase().replace(' ', "");
    let mut command = command.as_str();
    for prefix in ["请", "麻烦", "帮我", "帮忙"] {
        if let Some(rest) = command.strip_prefix(prefix) {
            command = rest;
        }
    }
    let commands = [
        "创建issue",
        "创建一个issue",
        "提交issue",
        "提交一个issue",
        "新建issue",
        "新建一个issue",
        "提issue",
        "提一个issue",
        "createissue",
        "createanissue",
        "/issue",
    ];
    if !commands.iter().any(|prefix| command.starts_with(prefix)) {
        return None;
    }
    if !commands.contains(&command) {
        return Some(Err(HELP));
    }
    let rest = lines.collect::<Vec<_>>().join("\n");
    let Some((title_line, body)) = rest.split_once('\n') else {
        return Some(Err(HELP));
    };
    let title_line = title_line.trim();
    let title = ["标题：", "标题:", "Title:", "title:"]
        .iter()
        .find_map(|prefix| title_line.strip_prefix(prefix))
        .map(str::trim)
        .unwrap_or("");
    let body = body.trim_start();
    let body = ["内容：", "内容:", "正文：", "正文:", "Body:", "body:"]
        .iter()
        .find_map(|prefix| body.strip_prefix(prefix))
        .map(str::trim)
        .unwrap_or("");
    if title.is_empty() || body.is_empty() {
        return Some(Err(HELP));
    }
    if title.chars().count() > 120 {
        return Some(Err("Issue 标题不能超过 120 个字符，请缩短后重新发送。"));
    }
    if body.chars().count() > 12_000 {
        return Some(Err("Issue 内容不能超过 12000 个字符，请缩短后重新发送。"));
    }
    Some(Ok(IssueRequest {
        title: title.to_string(),
        body: body.to_string(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_issue_command_keeps_the_supplied_title_and_body() {
        let parsed = parse("创建 Issue\n标题：登录失败\n内容：请检查\n第二行")
            .unwrap()
            .unwrap();
        assert_eq!(parsed.title, "登录失败");
        assert_eq!(parsed.body, "请检查\n第二行");
        assert!(parse("如何创建 issue？").is_none());
        assert!(parse("请帮我创建一个 issue\n标题：故障\n内容：错误")
            .unwrap()
            .is_ok());
        assert!(parse("帮我创建 issue 标题：故障").unwrap().is_err());
        assert!(parse("创建 issue\n标题：缺正文").unwrap().is_err());
        assert!(
            parse(&format!("创建 issue\n标题：{}\n内容：x", "x".repeat(121)))
                .unwrap()
                .is_err()
        );
    }
}
