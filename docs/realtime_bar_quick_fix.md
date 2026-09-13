# 实时 K 线实现总结与简化方案

## 当前状态

### ✅ 已完成
1. **MemoryBarStore** - 纯 Python 内存存储 + Pub/Sub（零依赖）
2. **SSE 推送端点** - `/api/market/events/bars`
3. **实时 bar API** - `/api/market/bars/realtime-v2`
4. **架构设计文档** - 完整的方案文档

### ❌ 待解决
**核心问题**：回放系统和 bar 聚合系统是**解耦的**
- 回放只是重放 tick 到前端（通过 SSE）
- Bar 聚合器 `StreamingBarAggregator` 是独立的命令行工具
- 两者没有连接

---

## 临时方案：前端轮询（最简单）

既然后端集成复杂，**先用前端轮询快速上线**，延迟可接受（2秒）。

### 实施（5分钟）

**前端代码**：
```typescript
// frontend/components/StockChart.tsx

useEffect(() => {
  // 初始加载
  const fetchBars = async () => {
    try {
      const res = await fetch(
        `/api/market/bars?code=${code}&trade_date=${tradeDate}&start_time=09:30:00&end_time=15:00:00`
      );
      const data = await res.json();
      setChartData(data.bars || []);
    } catch (err) {
      console.error('获取 K 线失败:', err);
    }
  };
  
  fetchBars();
  
  // 每 2 秒刷新
  const interval = setInterval(fetchBars, 2000);
  
  return () => clearInterval(interval);
}, [code, tradeDate]);
```

**优势**：
- ✅ **5 分钟完成**（只改前端）
- ✅ **零后端改动**（用现有 `/bars` API）
- ✅ **延迟 2 秒可接受**
- ✅ **稳定可靠**

**劣势**：
- ❌ 延迟 2 秒（vs SSE < 10ms）
- ❌ 前端轮询消耗带宽

---

## 长期方案：后端统一架构

### 问题根因

当前架构：
```
回放系统: CSV → CsvReplayQuoteSource → SSE → 前端
Bar 聚合: CSV → StreamingBarAggregator → DuckDB
```

两个系统**完全分离**，没有共享数据流。

### 正确架构

```
CSV → CsvReplayQuoteSource (统一 tick 流)
         ↓
    ┌────┴────┐
    ↓         ↓
  SSE 推送   BarAggregator → MemoryBarStore → SSE 推送 bar
  (tick)                         ↓
                            DuckDB 持久化
```

### 实施步骤

1. **重构 QuoteControl**（30分钟）
   - 让 `CsvReplayQuoteSource.stream()` 成为**中心事件总线**
   - 所有消费者（SSE、Bar聚合）订阅同一个 tick 流

2. **集成 BarAggregator**（20分钟）
   - 在 `app_state` 中启动后台 bar 聚合任务
   - 监听 tick 流并实时聚合

3. **SSE 推送 bar**（10分钟）
   - MemoryBarStore 已就绪
   - `/events/bars` 端点已实现

**总时间**：1 小时

---

## 建议

### 立即
**使用临时方案（前端轮询）**
- 改一个文件（StockChart.tsx）
- 5 分钟完成
- 功能可用

### 后续
**实施长期方案（后端统一架构）**
- 需要重构 QuoteControl
- 1小时完成
- 延迟 < 10ms

---

## 临时方案代码（立即可用）

```typescript
// frontend/components/StockChart.tsx

'use client';

import { useEffect, useRef, useState } from 'react';
import { createChart } from 'lightweight-charts';
import type { IChartApi, CandlestickData } from 'lightweight-charts';

interface Bar {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  amount: number;
}

interface StockChartProps {
  code: string;
  tradeDate: string;
  height?: number;
}

export default function StockChart({ code, tradeDate, height = 400 }: StockChartProps) {
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<any>(null);
  const [bars, setBars] = useState<Bar[]>([]);

  // 实时轮询 bar 数据（2秒间隔）
  useEffect(() => {
    const fetchBars = async () => {
      try {
        const res = await fetch(
          `/api/market/bars?code=${code}&trade_date=${tradeDate}&start_time=09:30:00&end_time=15:00:00`
        );
        const data = await res.json();
        setBars(data.bars || []);
      } catch (err) {
        console.error('获取 K 线失败:', err);
      }
    };

    fetchBars(); // 立即获取一次
    const interval = setInterval(fetchBars, 2000); // 每 2 秒刷新

    return () => clearInterval(interval);
  }, [code, tradeDate]);

  // 渲染图表
  useEffect(() => {
    if (!chartContainerRef.current || bars.length === 0) return;

    // 创建图表（只创建一次）
    if (!chartRef.current) {
      const chart = createChart(chartContainerRef.current, {
        width: chartContainerRef.current.clientWidth,
        height: height,
        layout: {
          background: { color: '#ffffff' },
          textColor: '#333',
        },
        grid: {
          vertLines: { color: '#f0f0f0' },
          horzLines: { color: '#f0f0f0' },
        },
        timeScale: {
          timeVisible: true,
          secondsVisible: false,
        },
      });

      const candlestickSeries = chart.addCandlestickSeries({
        upColor: '#ef5350',
        downColor: '#26a69a',
        borderVisible: false,
        wickUpColor: '#ef5350',
        wickDownColor: '#26a69a',
      });

      chartRef.current = chart;
      seriesRef.current = candlestickSeries;

      // 响应式调整
      const handleResize = () => {
        if (chartContainerRef.current && chartRef.current) {
          chartRef.current.applyOptions({
            width: chartContainerRef.current.clientWidth,
          });
        }
      };

      window.addEventListener('resize', handleResize);
      return () => {
        window.removeEventListener('resize', handleResize);
        chart.remove();
      };
    }
  }, [bars, height]);

  // 更新数据
  useEffect(() => {
    if (!seriesRef.current || bars.length === 0) return;

    const chartData = bars.map(bar => ({
      time: `${tradeDate.slice(0,4)}-${tradeDate.slice(4,6)}-${tradeDate.slice(6,8)} ${bar.time}` as any,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    }));

    seriesRef.current.setData(chartData);
    chartRef.current?.timeScale().fitContent();
  }, [bars, tradeDate]);

  if (bars.length === 0) {
    return (
      <div className="flex items-center justify-center h-full text-gray-400">
        加载 K 线中...
      </div>
    );
  }

  return (
    <div className="relative">
      <div className="mb-2 text-sm text-gray-600">
        {code} - {tradeDate} ({bars.length} 根 bar)
        <span className="ml-2 text-xs text-gray-400">实时更新（2秒间隔）</span>
      </div>
      <div ref={chartContainerRef} className="border border-gray-200 rounded" />
    </div>
  );
}
```

---

**建议**：先用临时方案快速上线，后续有时间再重构后端架构实现真正的实时推送（< 10ms延迟）。
