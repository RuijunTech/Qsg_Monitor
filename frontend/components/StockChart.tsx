/**
 * 股票分钟 K 线图组件（#34）
 * 
 * 使用 Lightweight Charts 渲染分钟 bar 数据
 * 功能：缩放、十字光标、时间范围选择
 */

'use client';

import { useEffect, useRef, useState } from 'react';
import { createChart } from 'lightweight-charts';
import type { IChartApi, CandlestickData, Time } from 'lightweight-charts';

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
  bars: Bar[];
  height?: number;
}

export default function StockChart({ code, tradeDate, bars, height = 400 }: StockChartProps) {
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<any>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!chartContainerRef.current || bars.length === 0) return;

    // 创建图表
    const chart = createChart(chartContainerRef.current, {
      width: chartContainerRef.current.clientWidth,
      height,
      layout: {
        background: { color: '#ffffff' },
        textColor: '#333',
      },
      grid: {
        vertLines: { color: '#f0f0f0' },
        horzLines: { color: '#f0f0f0' },
      },
      crosshair: {
        mode: 1, // 正常十字光标
      },
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        borderColor: '#d1d4dc',
      },
      rightPriceScale: {
        borderColor: '#d1d4dc',
      },
    } as any);

    // 添加 K 线序列
    const candlestickSeries = (chart as any).addCandlestickSeries({
      upColor: '#ef5350',
      downColor: '#26a69a',
      borderVisible: false,
      wickUpColor: '#ef5350',
      wickDownColor: '#26a69a',
    });

    // 转换数据格式
    const chartData: any[] = bars.map(bar => ({
      time: `${tradeDate.slice(0,4)}-${tradeDate.slice(4,6)}-${tradeDate.slice(6,8)} ${bar.time}`,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    }));

    candlestickSeries.setData(chartData);

    // 自适应
    (chart as any).timeScale().fitContent();

    chartRef.current = chart;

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
  }, [code, tradeDate, bars, height]);

  if (bars.length === 0) {
    return (
      <div className="flex items-center justify-center h-full text-gray-400">
        暂无 K 线数据
      </div>
    );
  }

  return (
    <div className="relative">
      <div className="mb-2 text-sm text-gray-600">
        {code} - {tradeDate} ({bars.length} 根 bar)
      </div>
      <div ref={chartContainerRef} className="border border-gray-200 rounded" />
    </div>
  );
}
