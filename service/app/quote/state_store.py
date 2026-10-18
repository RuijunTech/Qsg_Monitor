"""Quote 状态持久化存储

功能：
1. 将回放状态保存到 SQLite
2. 服务重启后恢复上次状态
3. 支持状态历史查询

用途：
- 服务重启后自动恢复回放
- 状态可追溯
- 调试和排查
"""

import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 默认数据库路径（`QUOTE_STATE_DB` 可覆盖；/nas 对本机用户只读，回放环境需指向可写目录）
DEFAULT_DB_PATH = os.environ.get(
    "QUOTE_STATE_DB", "/nas/qsg_monitor/state/quote_state.db"
)


class QuoteStateStore:
    """Quote 状态持久化存储（SQLite）"""
    
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        """初始化状态存储
        
        Args:
            db_path: SQLite 数据库路径
        """
        self.db_path = db_path
        
        # 确保目录存在
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        
        # 初始化数据库
        self._init_db()
        logger.info(f"QuoteStateStore initialized: {db_path}")
    
    @contextmanager
    def _get_conn(self):
        """获取数据库连接（上下文管理器）"""
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row  # 返回字典
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    
    def _init_db(self):
        """初始化数据库表"""
        with self._get_conn() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS quote_state (
                    id INTEGER PRIMARY KEY,
                    mode TEXT NOT NULL,
                    date TEXT,
                    speed REAL,
                    csv_path TEXT,
                    data_type TEXT,
                    running INTEGER DEFAULT 0,
                    paused INTEGER DEFAULT 0,
                    latest_tick_time TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            # 创建历史表
            conn.execute('''
                CREATE TABLE IF NOT EXISTS quote_state_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mode TEXT NOT NULL,
                    date TEXT,
                    speed REAL,
                    csv_path TEXT,
                    data_type TEXT,
                    action TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
    
    def save_state(
        self,
        mode: str,
        date: str = "",
        speed: float = 0.0,
        csv_path: str = "",
        data_type: str = "unknown",
        running: bool = False,
        paused: bool = False,
        latest_tick_time: str = ""
    ):
        """保存当前状态
        
        Args:
            mode: live | replay
            date: 回放日期 YYYYMMDD
            speed: 加速倍率
            csv_path: CSV 文件路径
            data_type: full | limit_only | test | live
            running: 是否运行中
            paused: 是否暂停
            latest_tick_time: 最新 tick 时间
        """
        try:
            with self._get_conn() as conn:
                # 更新或插入当前状态（id=1 为当前状态）
                conn.execute('''
                    INSERT OR REPLACE INTO quote_state 
                    (id, mode, date, speed, csv_path, data_type, running, paused, latest_tick_time, updated_at)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (mode, date, speed, csv_path, data_type, 
                      1 if running else 0, 1 if paused else 0, 
                      latest_tick_time, datetime.now().isoformat()))
                
                # 记录历史
                conn.execute('''
                    INSERT INTO quote_state_history 
                    (mode, date, speed, csv_path, data_type, action)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (mode, date, speed, csv_path, data_type, 'save'))
            
            logger.info(f"State saved: mode={mode} date={date} data_type={data_type}")
        
        except Exception as e:
            logger.exception(f"Failed to save state: {e}")
    
    def load_state(self) -> Optional[dict]:
        """加载上次保存的状态
        
        Returns:
            {
                'mode': 'replay',
                'date': '20260911',
                'speed': 10.0,
                'csv_path': '/nas/.../tick.csv',
                'data_type': 'full',
                'running': False,
                'paused': False,
                'latest_tick_time': '14:30:05',
                'updated_at': '2026-09-14T00:30:00'
            }
            或 None（无状态）
        """
        try:
            with self._get_conn() as conn:
                row = conn.execute('SELECT * FROM quote_state WHERE id = 1').fetchone()
                
                if row:
                    state = {
                        'mode': row['mode'],
                        'date': row['date'] or '',
                        'speed': row['speed'] or 0.0,
                        'csv_path': row['csv_path'] or '',
                        'data_type': row['data_type'] or 'unknown',
                        'running': bool(row['running']),
                        'paused': bool(row['paused']),
                        'latest_tick_time': row['latest_tick_time'] or '',
                        'updated_at': row['updated_at']
                    }
                    logger.info(f"State loaded: mode={state['mode']} date={state['date']}")
                    return state
                
                logger.info("No saved state found")
                return None
        
        except Exception as e:
            logger.exception(f"Failed to load state: {e}")
            return None
    
    def clear_state(self):
        """清空当前状态"""
        try:
            with self._get_conn() as conn:
                conn.execute('DELETE FROM quote_state WHERE id = 1')
                conn.execute('''
                    INSERT INTO quote_state_history (mode, action)
                    VALUES (?, ?)
                ''', ('unknown', 'clear'))
            
            logger.info("State cleared")
        
        except Exception as e:
            logger.exception(f"Failed to clear state: {e}")
    
    def get_history(self, limit: int = 100) -> list[dict]:
        """获取状态历史
        
        Args:
            limit: 返回最近 N 条记录
        
        Returns:
            [
                {
                    'id': 123,
                    'mode': 'replay',
                    'date': '20260911',
                    'action': 'save',
                    'created_at': '2026-09-14T00:30:00'
                },
                ...
            ]
        """
        try:
            with self._get_conn() as conn:
                rows = conn.execute('''
                    SELECT * FROM quote_state_history 
                    ORDER BY created_at DESC 
                    LIMIT ?
                ''', (limit,)).fetchall()
                
                return [dict(row) for row in rows]
        
        except Exception as e:
            logger.exception(f"Failed to get history: {e}")
            return []
    
    def get_stats(self) -> dict:
        """获取统计信息
        
        Returns:
            {
                'has_saved_state': True,
                'last_updated': '2026-09-14T00:30:00',
                'history_count': 156,
                'db_size_mb': 0.5
            }
        """
        try:
            with self._get_conn() as conn:
                # 检查是否有保存的状态
                current = conn.execute('SELECT updated_at FROM quote_state WHERE id = 1').fetchone()
                
                # 历史记录数量
                history_count = conn.execute('SELECT COUNT(*) FROM quote_state_history').fetchone()[0]
                
                # 数据库文件大小
                db_size = Path(self.db_path).stat().st_size / 1024 / 1024 if Path(self.db_path).exists() else 0
                
                return {
                    'has_saved_state': current is not None,
                    'last_updated': current['updated_at'] if current else None,
                    'history_count': history_count,
                    'db_size_mb': round(db_size, 2)
                }
        
        except Exception as e:
            logger.exception(f"Failed to get stats: {e}")
            return {
                'has_saved_state': False,
                'last_updated': None,
                'history_count': 0,
                'db_size_mb': 0.0
            }


# 全局单例
quote_state_store = QuoteStateStore()
