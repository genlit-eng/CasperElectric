import json
import os
from datetime import datetime
from typing import List, Optional


def load_saved_exhibition_no(file_path: str) -> str:
    if not os.path.exists(file_path):
        return ""
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"기획전 번호 상태 파일 로드 중 오류 발생: {exc}")
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("exhibition_no") or "").strip()


class StateStore:
    def __init__(
        self,
        file_path: str = "state.json",
        exhibition_no: str = "",
        scope_id: str = "",
    ) -> None:
        self.file_path = file_path
        self.exhibition_no = (exhibition_no or "").strip()
        self.scope_id = (scope_id or "").strip()
        self.is_exhibition_changed = False
        self.previous_exhibition_no: Optional[str] = None

    def load(self) -> List[str]:
        if not os.path.exists(self.file_path):
            return []

        try:
            with open(self.file_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)

                # Format 1: Modern dictionary format with exhibition tracking
                if isinstance(data, dict):
                    saved_exhb = str(data.get("exhibition_no", "")).strip()
                    self.previous_exhibition_no = saved_exhb or None
                    # 브라우저가 실제로 새 기획전을 발견한 경우에만 변경으로 처리
                    # (monitor.py가 state.json 번호를 우선 사용하므로,
                    #  saved_exhb ≠ self.exhibition_no = 브라우저가 다른 번호를 감지한 경우)
                    if self.exhibition_no and saved_exhb != self.exhibition_no:
                        self.is_exhibition_changed = True
                        print(
                            f"[기획전 변경 감지] 기획전이 '{saved_exhb}'에서 '{self.exhibition_no}'(으)로 "
                            f"변경되어 기존 차량 상태 목록을 자동으로 초기화합니다."
                        )
                        return []
                    saved_scope = str(data.get("scan_scope_id") or "").strip()
                    if self.scope_id and saved_scope != self.scope_id:
                        print(
                            "[조회 범위 변경] 차량 수집 범위가 변경되어 "
                            "기존 차량 상태 목록을 초기화합니다."
                        )
                        return []
                    return [str(item) for item in data.get("seen_ids", [])]

                # Format 2: Legacy list format
                if isinstance(data, list):
                    self.previous_exhibition_no = None
                    if self.exhibition_no:
                        self.is_exhibition_changed = True
                        print(
                            "[기획전 변경 감지] 기존 상태 파일에 기획전 번호가 없어 "
                            f"차량 상태를 초기화하고 {self.exhibition_no} 기준으로 시작합니다."
                        )
                        return []
                    return [str(item) for item in data]
        except Exception as exc:
            print(f"상태 파일 로드 중 오류 발생: {exc}")

        return []

    def save(self, ids: List[str]) -> None:
        if not self.exhibition_no:
            raise ValueError("기획전 번호 없이 상태를 저장할 수 없습니다.")
        payload = {
            "exhibition_no": self.exhibition_no,
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "seen_ids": list(dict.fromkeys(str(item) for item in ids)),
        }
        if self.scope_id:
            payload["scan_scope_id"] = self.scope_id
        with open(self.file_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)

    def add(self, new_ids: List[str]) -> None:
        current = self.load()
        combined = list(dict.fromkeys(current + [str(item) for item in new_ids]))
        self.save(combined)

    @staticmethod
    def merge_with_remote(file_path: str = "state.json", git_ref: str = "origin/main:state.json") -> bool:
        import subprocess
        remote_data = {}
        try:
            res = subprocess.check_output(["git", "show", git_ref], text=True, stderr=subprocess.DEVNULL)
            remote_data = json.loads(res)
        except Exception:
            pass

        local_data = {}
        try:
            if os.path.exists(file_path):
                with open(file_path, "r", encoding="utf-8") as f:
                    local_data = json.load(f)
        except Exception:
            pass

        local_exhb = str(local_data.get("exhibition_no") or "").strip()
        remote_exhb = str(remote_data.get("exhibition_no") or "").strip()
        exhb = local_exhb or remote_exhb
        local_scope = str(local_data.get("scan_scope_id") or "").strip()
        remote_scope = str(remote_data.get("scan_scope_id") or "").strip()
        local_ids = local_data.get("seen_ids", []) if isinstance(local_data.get("seen_ids"), list) else []
        remote_ids = remote_data.get("seen_ids", []) if isinstance(remote_data.get("seen_ids"), list) else []
        if local_exhb and remote_exhb and local_exhb != remote_exhb:
            merged_ids = list(dict.fromkeys(local_ids))
        elif local_scope and remote_scope and local_scope != remote_scope:
            merged_ids = list(dict.fromkeys(local_ids))
        elif local_scope and not remote_scope:
            merged_ids = list(dict.fromkeys(local_ids))
        elif remote_scope and not local_scope:
            merged_ids = list(dict.fromkeys(remote_ids))
        else:
            merged_ids = list(dict.fromkeys(remote_ids + local_ids))

        t_local = local_data.get("last_updated", "")
        t_remote = remote_data.get("last_updated", "")
        last_t = max(t_local, t_remote) or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        merged = {
            "exhibition_no": exhb,
            "last_updated": last_t,
            "seen_ids": merged_ids
        }
        if local_scope or remote_scope:
            merged["scan_scope_id"] = local_scope or remote_scope
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        return True
