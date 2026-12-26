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

use pc_gateway_types::ContextAssembly;

fn memory_limit() -> u32 {
    ContextAssembly::memory_only().sections[0].limit
}

#[test]
fn memory_only_honors_the_assembly_limit_environment() {
    std::env::remove_var("PC_GATEWAY_ASSEMBLY_LIMIT");
    assert_eq!(memory_limit(), 8);

    std::env::set_var("PC_GATEWAY_ASSEMBLY_LIMIT", "3");
    assert_eq!(memory_limit(), 3);

    for invalid in ["0", "9", "invalid", ""] {
        std::env::set_var("PC_GATEWAY_ASSEMBLY_LIMIT", invalid);
        assert_eq!(memory_limit(), 8, "invalid limit {invalid:?}");
    }
}
