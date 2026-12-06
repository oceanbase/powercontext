; Copyright (c) 2026 OceanBase.
; SPDX-License-Identifier: Apache-2.0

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
