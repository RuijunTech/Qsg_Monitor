"""进程内共享状态（M4/M7 骨架用单例；M5+ 多进程部署时替换为 Redis/NATS）。"""

from .ai_generation.catalog import MetadataCatalog
from .ai_generation.client import default_client
from .ai_generation.prompts import PromptBuilder
from .ai_generation.service import ArtifactGenerationService, InMemoryActivation
from .ai_generation.store import InMemoryArtifactStore
from .ai_generation.validation import ExpressionValidator
from .ingress.bus import RecordBus
from .quote.conditions import QuoteConditionEngine
from .subscriptions.store import InMemorySubscriptionStore

bus = RecordBus()
store = InMemorySubscriptionStore()
quote_engine = QuoteConditionEngine()

# 行情运行控制器（issue #31：运行时 live/replay 热切换）；由 lifespan 启动时注入。
quote_control = None  # type: ignore[assignment]

# 信号摄入管理器（quote-ingest 子进程 + 共享内存信号轮询）；由 lifespan 启动时注入。
signal_ingest = None  # type: ignore[assignment]

# M7 AI 生成
artifact_store = InMemoryArtifactStore()
catalog = MetadataCatalog()
validator = ExpressionValidator(catalog)
prompts = PromptBuilder(catalog)
activation = InMemoryActivation()
generation_service = ArtifactGenerationService(
    client=default_client(),
    store=artifact_store,
    catalog=catalog,
    validator=validator,
    prompts=prompts,
    activation=activation,
)
