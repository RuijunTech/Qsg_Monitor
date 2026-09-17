/**
 * 股票分钟 K 线图组件（#34）
 * 
 * 使用 Lightweight Charts 渲染分钟 bar 数据
 * 功能：缩放、十字光标、实时更新（2秒轮询）
 */

'use client';

import { useEffect, useRef, useState } from 'react';
import { CandlestickSeries, createChart } from 'lightweight-charts';
import type { IChartApi, Time } from 'lightweight-charts';

interface Bar {
  time: string;  // "HH:MM:SS"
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
  const [loading, setLoading] = useState(true);
  const [lastUpdate, setLastUpdate] = useState<string>('');

  // 实时轮询 bar 数据（2秒间隔）
  useEffect(() => {
    const fetchBars = async () => {
      try {
        const res = await fetch(
          `/api/market/bars?code=${code}&trade_date=${tradeDate}&start_time=09:30:00&end_time=15:00:00`
        );
        const data = await res.json();
        setBars(data.bars || []);
        setLastUpdate(new Date().toLocaleTimeString());
        setLoading(false);
      } catch (err) {
        console.error('获取 K 线失败:', err);
        setLoading(false);
      }
    };

    fetchBars(); // 立即获取一次
    const interval = setInterval(fetchBars, 2000); // 每 2 秒刷新

    return () => clearInterval(interval);
  }, [code, tradeDate]);

  // 初始化图表（只创建一次）
  useEffect(() => {
    if (!chartContainerRef.current) return;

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

    const candlestickSeries = chart.addSeries(CandlestickSeries, {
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

    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(handleResize) : null;
    observer?.observe(chartContainerRef.current);
    window.addEventListener('resize', handleResize);

    return () => {
      window.removeEventListener('resize', handleResize);
      observer?.disconnect();
      chart.remove();
      chartRef.current = null;
      seriesRef.current = null;
    };
  }, [height]);

  // 更新图表数据
  useEffect(() => {
    if (!seriesRef.current) return;

    const chartData = bars.map(bar => ({
      time: `${tradeDate.slice(0,4)}-${tradeDate.slice(4,6)}-${tradeDate.slice(6,8)} ${bar.time}` as Time,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    }));

    seriesRef.current.setData(chartData);
    if (chartData.length > 0) {
      chartRef.current?.timeScale().fitContent();
    }
  }, [bars, tradeDate]);

  return (
    <div className="relative">
      <div className="mb-2 text-sm text-gray-600 flex justify-between items-center">
        <span>
          {code} - {tradeDate} ({bars.length} 根 bar)
        </span>
        <span className="text-xs text-gray-400">
          实时更新 · 最后刷新: {lastUpdate}
        </span>
      </div>
      <div className="relative border border-gray-200 rounded" style={{ height: `${height}px` }}>
        <div ref={chartContainerRef} className="h-full w-full" />
        {loading && <div className="absolute inset-0 flex items-center justify-center bg-white/80 text-sm text-gray-400">加载 K 线中...</div>}
        {!loading && bars.length === 0 && <div className="absolute inset-0 flex items-center justify-center bg-white/80 text-sm text-gray-400">暂无 K 线数据</div>}
      </div>
    </div>
  );
}
