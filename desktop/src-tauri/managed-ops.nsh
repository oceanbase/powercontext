; Copyright (c) 2026 OceanBase.
;
; Licensed under the Apache License, Version 2.0 (the "License");
; you may not use this file except in compliance with the License.
; You may obtain a copy of the License at
;
; http://www.apache.org/licenses/LICENSE-2.0
;
; Unless required by applicable law or agreed to in writing, software
; distributed under the License is distributed on an "AS IS" BASIS,
; WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
; See the License for the specific language governing permissions and
; limitations under the License.

!macro NSIS_HOOK_POSTINSTALL
  DetailPrint "Preparing the local service helper..."
  ClearErrors
  ExecWait '"$INSTDIR\powercontext-desktop.exe" --provision-ops' $0
  ${If} ${Errors}
  ${OrIf} $0 != 0
    SetErrorLevel 1
    Abort "Could not prepare the local service helper. Run the installer again to repair it."
  ${EndIf}
  Delete "$INSTDIR\ops.tar.gz"
!macroend
