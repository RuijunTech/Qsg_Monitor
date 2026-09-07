"""Downloader registry for the currently implemented Tushare APIs."""

from .top_list import TopListDownloader
from .top_inst import TopInstDownloader
from .limit_list_ths import LimitListThsDownloader
from .limit_cpt_list import LimitCptListDownloader
from .dc_index import DcIndexDownloader
from .dc_member import DcMemberDownloader
from .limit_list_d import LimitListDDownloader
from .limit_step import LimitStepDownloader
from .ths_index import ThsIndexDownloader
from .ths_daily import ThsDailyDownloader
from .ths_member import ThsMemberDownloader
from .dc_daily import DcDailyDownloader
from .stk_auction import StkAuctionDownloader
from .hm_list import HmListDownloader
from .hm_detail import HmDetailDownloader
from .ths_hot import ThsHotDownloader
from .dc_hot import DcHotDownloader
from .tdx_index import TdxIndexDownloader
from .tdx_member import TdxMemberDownloader
from .tdx_daily import TdxDailyDownloader
from .kpl_list import KplListDownloader
from .kpl_concept_cons import KplConceptConsDownloader

DOWNLOADERS = {
    "limit_list_d": LimitListDDownloader,
    "limit_list_ths": LimitListThsDownloader,
    "limit_cpt_list": LimitCptListDownloader,
    "dc_index": DcIndexDownloader,
    "dc_member": DcMemberDownloader,
    "limit_step": LimitStepDownloader,
    "top_inst": TopInstDownloader,
    "top_list": TopListDownloader,
    "ths_index": ThsIndexDownloader,
    "ths_daily": ThsDailyDownloader,
    "ths_member": ThsMemberDownloader,
    "dc_daily": DcDailyDownloader,
    "stk_auction": StkAuctionDownloader,
    "hm_list": HmListDownloader,
    "hm_detail": HmDetailDownloader,
    "ths_hot": ThsHotDownloader,
    "dc_hot": DcHotDownloader,
    "tdx_index": TdxIndexDownloader,
    "tdx_member": TdxMemberDownloader,
    "tdx_daily": TdxDailyDownloader,
    "kpl_list": KplListDownloader,
    "kpl_concept_cons": KplConceptConsDownloader,
}

__all__ = ["DOWNLOADERS"]
