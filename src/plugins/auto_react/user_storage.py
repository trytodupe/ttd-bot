import json
from pathlib import Path
from typing import Set

class UserStorage:
    """简单的用户ID存储装置"""
    
    def __init__(self, file_path: Path):
        """
        初始化存储装置
        
        Args:
            file_path: 数据文件路径
        """
        self.file_path = file_path
        self._users: Set[str] = set()
        self._load()
    
    def _load(self) -> None:
        """从文件读取用户ID列表"""
        if self.file_path.exists():
            try:
                with open(self.file_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    self._users = set(data) if isinstance(data, list) else set()
            except (json.JSONDecodeError, IOError):
                self._users = set()
        else:
            self._users = set()
    
    def _save(self) -> None:
        """将用户ID列表保存到文件"""
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.file_path, 'w', encoding='utf-8') as f:
            json.dump(sorted(list(self._users)), f, ensure_ascii=False, indent=2)
    
    def add_user(self, user_id: str) -> bool:
        """
        添加用户ID
        
        Args:
            user_id: 用户ID
            
        Returns:
            是否添加成功（新增的情况）
        """
        if user_id not in self._users:
            self._users.add(user_id)
            self._save()
            return True
        return False
    
    def remove_user(self, user_id: str) -> bool:
        """
        删除用户ID
        
        Args:
            user_id: 用户ID
            
        Returns:
            是否删除成功
        """
        if user_id in self._users:
            self._users.remove(user_id)
            self._save()
            return True
        return False
    
    def has_user(self, user_id: str) -> bool:
        """
        检查用户ID是否存在
        
        Args:
            user_id: 用户ID
            
        Returns:
            用户是否存在
        """
        return user_id in self._users
    
    def get_all_users(self) -> Set[str]:
        """
        获取所有用户ID
        
        Returns:
            用户ID集合
        """
        return self._users.copy()
    
    def clear_all(self) -> None:
        """清空所有用户ID"""
        self._users.clear()
        self._save()


class FixedReactionStorage:
    """Persistent mapping from user IDs to reaction IDs."""

    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._reactions: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.file_path.exists():
            return

        try:
            with self.file_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (json.JSONDecodeError, OSError):
            return

        if isinstance(data, dict) and isinstance(data.get("reactions"), dict):
            data = data["reactions"]
        if not isinstance(data, dict):
            return

        self._reactions = {
            str(user_id): str(reaction_id)
            for user_id, reaction_id in data.items()
            if str(user_id).strip() and str(reaction_id).strip()
        }

    def _save(self) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        with self.file_path.open("w", encoding="utf-8") as handle:
            json.dump(
                {"reactions": dict(sorted(self._reactions.items()))},
                handle,
                ensure_ascii=False,
                indent=2,
            )

    def set_reaction(self, user_id: str, reaction_id: str) -> bool:
        normalized_user_id = str(user_id).strip()
        normalized_reaction_id = str(reaction_id).strip()
        if not normalized_user_id or not normalized_reaction_id:
            raise ValueError("Invalid fixed reaction")

        if self._reactions.get(normalized_user_id) == normalized_reaction_id:
            return False

        self._reactions[normalized_user_id] = normalized_reaction_id
        self._save()
        return True

    def remove_reaction(self, user_id: str) -> bool:
        normalized_user_id = str(user_id).strip()
        if normalized_user_id not in self._reactions:
            return False

        self._reactions.pop(normalized_user_id)
        self._save()
        return True

    def get_reaction(self, user_id: str) -> str | None:
        return self._reactions.get(str(user_id).strip())

    def get_all_reactions(self) -> dict[str, str]:
        return self._reactions.copy()
